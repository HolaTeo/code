#!/usr/bin/env python3
"""사진 / 영상 파일을 연도(또는 연도-월) · 테마별 폴더로 정리하는 도구.

표준 라이브러리만으로 동작합니다. Pillow 가 설치돼 있으면 사진의 EXIF
'촬영일(DateTimeOriginal)' 을 우선 사용하고, 없으면 파일의 수정 시각을
기준으로 날짜를 정합니다.

기본값은 '미리보기(dry-run)' 입니다. 실제로 파일을 옮기려면 --apply 를
붙여야 합니다.

사용 예시
---------
    # 1) 무엇이 어디로 옮겨질지 미리 보기 (안전, 파일 안 건드림)
    python organize_photos.py ~/Pictures

    # 2) 실제로 정리 (연도/월 폴더, 원본은 복사가 아니라 이동)
    python organize_photos.py ~/Pictures --apply --by month

    # 3) 폴더 이름(테마)까지 반영해서 '연도/테마' 구조로
    python organize_photos.py ~/Pictures --apply --theme-from-folder

    # 4) 클라우드로 옮기면 좋을 후보(오래됐거나 큰 파일) 리포트만 출력
    python organize_photos.py ~/Pictures --report --older-than 365 --larger-than 20
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# 다룰 파일 확장자
# ---------------------------------------------------------------------------
PHOTO_EXTS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".tif",
    ".heic", ".heif", ".webp", ".raw", ".cr2", ".nef", ".arw", ".dng",
}
VIDEO_EXTS = {
    ".mp4", ".mov", ".avi", ".mkv", ".m4v", ".3gp", ".webm", ".mts", ".wmv",
}
MEDIA_EXTS = PHOTO_EXTS | VIDEO_EXTS


# ---------------------------------------------------------------------------
# EXIF 촬영일 읽기 (Pillow 가 있을 때만)
# ---------------------------------------------------------------------------
def _exif_datetime(path: Path) -> dt.datetime | None:
    """사진의 EXIF 촬영일을 datetime 으로 반환. 못 읽으면 None."""
    try:
        from PIL import Image  # type: ignore
    except Exception:
        return None

    try:
        with Image.open(path) as img:
            exif = img.getexif()
            if not exif:
                return None
            # 0x9003 = DateTimeOriginal, 0x0132 = DateTime
            for tag in (0x9003, 0x0132):
                value = exif.get(tag)
                if value:
                    # 형식: "YYYY:MM:DD HH:MM:SS"
                    return dt.datetime.strptime(str(value)[:19], "%Y:%m:%d %H:%M:%S")
    except Exception:
        return None
    return None


def file_datetime(path: Path) -> dt.datetime:
    """파일의 대표 날짜. EXIF 촬영일 우선, 없으면 수정 시각."""
    if path.suffix.lower() in PHOTO_EXTS:
        taken = _exif_datetime(path)
        if taken:
            return taken
    return dt.datetime.fromtimestamp(path.stat().st_mtime)


# ---------------------------------------------------------------------------
# 데이터 모델
# ---------------------------------------------------------------------------
@dataclass
class MediaFile:
    path: Path
    when: dt.datetime
    size: int
    theme: str | None = None

    @property
    def is_video(self) -> bool:
        return self.path.suffix.lower() in VIDEO_EXTS


@dataclass
class Plan:
    moves: list[tuple[Path, Path]] = field(default_factory=list)  # (src, dst)
    skipped: list[tuple[Path, str]] = field(default_factory=list)  # (src, 이유)


# ---------------------------------------------------------------------------
# 스캔
# ---------------------------------------------------------------------------
def scan(root: Path, recursive: bool, theme_from_folder: bool) -> list[MediaFile]:
    files: list[MediaFile] = []
    walker = root.rglob("*") if recursive else root.glob("*")
    for p in walker:
        if not p.is_file():
            continue
        if p.suffix.lower() not in MEDIA_EXTS:
            continue
        try:
            stat = p.stat()
        except OSError:
            continue
        theme = None
        if theme_from_folder and p.parent != root:
            # root 바로 아래 첫 번째 하위 폴더 이름을 테마로 사용
            try:
                theme = p.relative_to(root).parts[0]
            except ValueError:
                theme = p.parent.name
        files.append(
            MediaFile(path=p, when=file_datetime(p), size=stat.st_size, theme=theme)
        )
    return files


# ---------------------------------------------------------------------------
# 목적지 경로 계산
# ---------------------------------------------------------------------------
def destination(mf: MediaFile, dest_root: Path, by: str) -> Path:
    parts: list[str] = []
    if mf.theme:
        parts.append(_safe_name(mf.theme))
    parts.append(f"{mf.when.year:04d}")
    if by == "month":
        parts.append(f"{mf.when.year:04d}-{mf.when.month:02d}")
    # 영상은 연도 폴더 안의 'Videos' 하위로 한 번 더 분리
    if mf.is_video:
        parts.append("Videos")
    return dest_root.joinpath(*parts, mf.path.name)


def _safe_name(name: str) -> str:
    bad = '<>:"/\\|?*'
    cleaned = "".join("_" if c in bad else c for c in name).strip(" .")
    return cleaned or "untitled"


def _dedup_path(dst: Path, src: Path, seen: set[Path]) -> Path:
    """목적지에 같은 이름이 있으면 내용 비교 후 번호를 붙여 충돌 회피."""
    if dst not in seen and not dst.exists():
        return dst
    # 이미 똑같은 내용이면 (같은 파일) 그대로 둠 — 호출부에서 skip 처리
    if dst.exists() and dst.is_file() and _same_file(dst, src):
        return dst
    stem, suffix = dst.stem, dst.suffix
    i = 1
    while True:
        candidate = dst.with_name(f"{stem}_{i}{suffix}")
        if candidate not in seen and not candidate.exists():
            return candidate
        i += 1


def _same_file(a: Path, b: Path) -> bool:
    try:
        if a.stat().st_size != b.stat().st_size:
            return False
        return _md5(a) == _md5(b)
    except OSError:
        return False


def _md5(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        while data := f.read(chunk):
            h.update(data)
    return h.hexdigest()


def build_plan(files: list[MediaFile], dest_root: Path, by: str) -> Plan:
    plan = Plan()
    seen: set[Path] = set()
    for mf in files:
        dst = destination(mf, dest_root, by)
        if dst == mf.path:
            plan.skipped.append((mf.path, "이미 올바른 위치"))
            continue
        final = _dedup_path(dst, mf.path, seen)
        if final.exists() and _same_file(final, mf.path):
            plan.skipped.append((mf.path, "동일 파일이 이미 존재(중복)"))
            continue
        seen.add(final)
        plan.moves.append((mf.path, final))
    return plan


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------
def apply_plan(plan: Plan, copy: bool) -> None:
    for src, dst in plan.moves:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if copy:
            shutil.copy2(src, dst)
        else:
            shutil.move(str(src), str(dst))


# ---------------------------------------------------------------------------
# 클라우드 이전 후보 리포트
# ---------------------------------------------------------------------------
def cloud_candidates(
    files: list[MediaFile], older_than_days: int, larger_than_mb: float
) -> list[MediaFile]:
    now = dt.datetime.now()
    cutoff = now - dt.timedelta(days=older_than_days)
    min_bytes = int(larger_than_mb * 1024 * 1024)
    result = [
        mf
        for mf in files
        if mf.when < cutoff or mf.size >= min_bytes
    ]
    result.sort(key=lambda m: m.size, reverse=True)
    return result


def human_size(n: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    f = float(n)
    for u in units:
        if f < 1024 or u == units[-1]:
            return f"{f:.1f}{u}"
        f /= 1024
    return f"{f:.1f}TB"


# ---------------------------------------------------------------------------
# 출력 헬퍼
# ---------------------------------------------------------------------------
def print_summary(files: list[MediaFile], root: Path) -> None:
    total = sum(f.size for f in files)
    photos = [f for f in files if not f.is_video]
    videos = [f for f in files if f.is_video]
    by_year: dict[int, int] = {}
    for f in files:
        by_year[f.when.year] = by_year.get(f.when.year, 0) + f.size

    print(f"\n📊 스캔 요약: {root}")
    print(f"  - 총 파일: {len(files)}개  ({human_size(total)})")
    print(f"  - 사진: {len(photos)}개 / 영상: {len(videos)}개")
    if by_year:
        print("  - 연도별 용량:")
        for year in sorted(by_year):
            print(f"      {year}: {human_size(by_year[year])}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="사진/영상을 연도·테마별 폴더로 정리하고 클라우드 이전 후보를 찾아줍니다."
    )
    ap.add_argument("source", type=Path, help="정리할 사진/영상이 들어있는 폴더")
    ap.add_argument(
        "--dest", type=Path, default=None,
        help="정리 결과를 둘 폴더 (기본: source 와 동일, 제자리 정리)",
    )
    ap.add_argument(
        "--by", choices=["year", "month"], default="year",
        help="폴더 단위: year(연도) 또는 month(연도-월). 기본 year",
    )
    ap.add_argument(
        "--theme-from-folder", action="store_true",
        help="현재 하위 폴더 이름을 테마로 사용해 '테마/연도' 구조로 정리",
    )
    ap.add_argument(
        "--no-recursive", action="store_true",
        help="하위 폴더까지 내려가지 않고 source 바로 아래만 스캔",
    )
    ap.add_argument(
        "--copy", action="store_true",
        help="이동 대신 복사 (원본 보존)",
    )
    ap.add_argument(
        "--apply", action="store_true",
        help="실제로 파일을 옮김. 없으면 미리보기만(dry-run)",
    )
    ap.add_argument(
        "--report", action="store_true",
        help="클라우드 이전 후보 리포트도 함께 출력",
    )
    ap.add_argument(
        "--older-than", type=int, default=365,
        help="리포트: 며칠 이상 지난 파일을 후보로 (기본 365)",
    )
    ap.add_argument(
        "--larger-than", type=float, default=20.0,
        help="리포트: 몇 MB 이상 파일을 후보로 (기본 20)",
    )
    ap.add_argument(
        "--report-csv", type=Path, default=None,
        help="클라우드 후보를 CSV 파일로 저장할 경로",
    )
    args = ap.parse_args(argv)

    root: Path = args.source.expanduser().resolve()
    if not root.is_dir():
        print(f"❌ 폴더가 아닙니다: {root}", file=sys.stderr)
        return 2

    dest_root: Path = (args.dest or args.source).expanduser().resolve()

    files = scan(root, recursive=not args.no_recursive,
                 theme_from_folder=args.theme_from_folder)
    if not files:
        print(f"⚠️  {root} 안에서 사진/영상 파일을 찾지 못했습니다.")
        return 0

    print_summary(files, root)

    plan = build_plan(files, dest_root, args.by)

    mode = "복사" if args.copy else "이동"
    print(f"\n🗂️  정리 계획 ({mode}, 단위={args.by}"
          f"{', 테마반영' if args.theme_from_folder else ''}):")
    print(f"  - 옮길 파일: {len(plan.moves)}개")
    print(f"  - 건너뜀: {len(plan.skipped)}개")

    preview = plan.moves[:15]
    for src, dst in preview:
        try:
            rel_dst = dst.relative_to(dest_root)
        except ValueError:
            rel_dst = dst
        print(f"      {src.name}  →  {rel_dst}")
    if len(plan.moves) > len(preview):
        print(f"      ... 외 {len(plan.moves) - len(preview)}개")

    if args.apply:
        apply_plan(plan, copy=args.copy)
        print(f"\n✅ 완료: {len(plan.moves)}개 파일을 {mode}했습니다.")
    else:
        print("\n👀 미리보기(dry-run)입니다. 실제로 옮기려면 --apply 를 붙이세요.")

    if args.report:
        cands = cloud_candidates(files, args.older_than, args.larger_than)
        cand_total = sum(c.size for c in cands)
        print(f"\n☁️  클라우드 이전 후보 ({args.older_than}일 이상 또는 "
              f"{args.larger_than}MB 이상): {len(cands)}개, {human_size(cand_total)}")
        for c in cands[:15]:
            print(f"      {human_size(c.size):>9}  {c.when:%Y-%m-%d}  {c.path.name}")
        if len(cands) > 15:
            print(f"      ... 외 {len(cands) - 15}개")

        if args.report_csv:
            with args.report_csv.open("w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["path", "date", "size_bytes", "size_human", "is_video"])
                for c in cands:
                    w.writerow([str(c.path), f"{c.when:%Y-%m-%d}", c.size,
                                human_size(c.size), c.is_video])
            print(f"      📄 CSV 저장: {args.report_csv}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
