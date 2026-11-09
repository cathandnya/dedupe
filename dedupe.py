#!/usr/bin/env python3
"""
対話式・類似画像整理ツール（czkawka_cli を使用）。

知覚ハッシュで「見た目が似ている画像」を検出します。リサイズ版・再保存版・
わずかに加工した版なども対象になります（バイト単位の完全一致だけではありません）。

使い方:
  python3 dedupe.py [--max-diff N] [--min-size BYTES] [スキャンするディレクトリ ...]
    - 引数でディレクトリを渡せば、そのまま起動してスキャンします。
    - 引数を省略すると、起動後にパスの入力を求めます。

オプション:
  --max-diff N       類似と判定する最大の差（0〜40）。小さいほど厳密。
                     省略時は 5（czkawka のデフォルト）。
  --min-size BYTES   検出対象とする最小ファイルサイズ（バイト）。
                     省略時は 16384（czkawka のデフォルト）。小さなサムネイルは
                     知覚ハッシュでの比較に向かないため、既定値のままを推奨します。

流れ:
  ディレクトリ指定 → スキャン → 類似画像の一覧表示 → アクション選択 → 実行
  （完全削除を選んだときだけ、最後に y/n の確認があります）

各グループでは「ファイルサイズが最大」の画像を残します（高品質版を保持）。

前提:
  czkawka_cli が PATH 上にあること（brew install czkawka など）。
  PATH に無い場合は、環境変数 CZKAWKA_BIN に実行ファイルのフルパスを設定してください。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CZKAWKA_BIN = os.environ.get("CZKAWKA_BIN", "czkawka_cli")
KEEP_STRATEGY = "largest-size"   # 各グループで「ファイルサイズが最大」のものを残す
DEFAULT_MAX_DIFF = 5             # czkawka image の max-difference デフォルト
DEFAULT_MIN_SIZE = 16384         # czkawka image の minimal-file-size デフォルト
# 知覚ハッシュアルゴリズム。Blockhash は「とても似た画像」を見つけるのに強く、
# JPEG の再保存・リサイズによる差にも頑健（czkawka デフォルトの Gradient は
# 再保存版を取りこぼしやすい）。
HASH_ALG = "Blockhash"


# ---------- czkawka 実行 & 結果パース ----------

def run_czkawka(roots, json_path, max_diff=DEFAULT_MAX_DIFF, min_size=DEFAULT_MIN_SIZE):
    """czkawka_cli image（知覚ハッシュ＝類似画像）を実行し、結果を pretty JSON で書き出す。"""
    cmd = [CZKAWKA_BIN, "image",
           "-d", *[str(r) for r in roots],
           "-s", str(max_diff),
           "-m", str(min_size),
           "-g", HASH_ALG,
           "-N",
           "-p", str(json_path)]
    try:
        proc = subprocess.run(cmd)
    except FileNotFoundError:
        sys.exit(f"czkawka_cli が見つかりません（{CZKAWKA_BIN}）。\n"
                 "  brew install czkawka などで導入するか、環境変数 CZKAWKA_BIN に\n"
                 "  実行ファイルのフルパスを設定してください。")
    if proc.returncode not in (0, 11):   # 11 = 重複ありを示す czkawka の正常終了コード
        sys.exit(f"czkawka_cli が異常終了しました（exit={proc.returncode}）。")


def _path_of(d):
    for k in ("path", "Path", "file", "name"):
        v = d.get(k)
        if isinstance(v, str) and v:
            return v
    return None


def extract_groups(node, groups):
    """JSONを再帰走査し、'path'を持つオブジェクトの配列を類似グループとして拾う。"""
    if isinstance(node, list):
        if node and all(isinstance(x, dict) and _path_of(x) for x in node):
            paths = [_path_of(x) for x in node]
            if len(paths) >= 2:
                groups.append(paths)
            return
        for item in node:
            extract_groups(item, groups)
    elif isinstance(node, dict):
        for v in node.values():
            extract_groups(v, groups)


def parse_groups(json_path):
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        sys.exit(f"czkawka の結果JSONを読めませんでした: {e}")
    raw = []
    extract_groups(data, raw)
    groups = []
    for paths in raw:
        existing, seen = [], set()
        for p in paths:
            pth = Path(p)
            try:
                rp = pth.resolve()
            except OSError:
                rp = pth
            if rp in seen or not rp.exists():
                continue
            seen.add(rp)
            existing.append(rp)   # 解決済みパスで保持（keeper との比較を安全にする）
        if len(existing) >= 2:
            groups.append(existing)
    return groups


def _size_of(p):
    try:
        return p.stat().st_size
    except OSError:
        return 0


def choose_keeper(group, strategy):
    if strategy == "oldest":
        return min(group, key=lambda p: p.stat().st_mtime)
    if strategy == "newest":
        return max(group, key=lambda p: p.stat().st_mtime)
    if strategy == "alpha":
        return min(group, key=lambda p: str(p))
    if strategy == "shortest-path":
        return min(group, key=lambda p: (len(str(p)), str(p)))
    # largest-size: ファイルサイズが最大のものを残す（同サイズならパス最短で安定化）
    return max(group, key=lambda p: (_size_of(p), -len(str(p))))


# ---------- ゴミ箱送り ----------

def _applescript_quote(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def send_to_trash(path):
    try:
        from send2trash import send2trash as _s2t
        _s2t(str(path))
        return True
    except ImportError:
        pass
    if sys.platform == "darwin":
        script = f'tell application "Finder" to delete POSIX file {_applescript_quote(str(path))}'
        res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
        return res.returncode == 0
    print("  ! ゴミ箱送りには send2trash が必要です（pip install Send2Trash）", file=sys.stderr)
    return False


# ---------- 対話 ----------

def parse_args():
    """コマンドライン引数を (max_diff, min_size, action, [ディレクトリ...]) に分解する。

    action は --action の値を、ask_action() と同じ番号（"1" または "2"）にしたもの。
    指定されなければ None（対話で選ぶ）。
    """
    max_diff = DEFAULT_MAX_DIFF
    action = None
    min_size = DEFAULT_MIN_SIZE
    dirs = []
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        a = argv[i]
        for name in ("--max-diff", "--min-size", "--action"):
            val = None
            if a == name:
                if i + 1 >= len(argv):
                    sys.exit(f"{name} には値が必要です。")
                val = argv[i + 1]
                i += 2
            elif a.startswith(name + "="):
                val = a.split("=", 1)[1]
                i += 1
            if val is not None:
                if name == "--max-diff":
                    max_diff = _parse_max_diff(val)
                elif name == "--action":
                    action = _parse_action(val)
                else:
                    min_size = _parse_min_size(val)
                break
        else:
            if a.startswith("-"):
                sys.exit(f"不明なオプションです: {a}")
            dirs.append(a)
            i += 1
    return max_diff, min_size, action, dirs


# --action で指定できるアクション。完全削除は確認なしで実行させないため含めない。
ACTION_NAMES = {"quarantine": "1", "trash": "2"}


def _parse_action(raw):
    if raw not in ACTION_NAMES:
        sys.exit(f"--action には {' / '.join(ACTION_NAMES)} のいずれかを指定してください: {raw}")
    return ACTION_NAMES[raw]


def _parse_max_diff(raw):
    try:
        v = int(raw)
    except ValueError:
        sys.exit(f"--max-diff には整数を指定してください: {raw}")
    if not 0 <= v <= 40:
        sys.exit("--max-diff は 0〜40 の範囲で指定してください。")
    return v


def _parse_min_size(raw):
    try:
        v = int(raw)
    except ValueError:
        sys.exit(f"--min-size には整数を指定してください: {raw}")
    if v < 1:
        sys.exit("--min-size は 1 以上を指定してください。")
    return v


def ask_directories(dirs):
    """渡されたディレクトリがあればそれを、無ければ対話で1つ尋ねる。"""
    if dirs:
        return [Path(a).expanduser().resolve() for a in dirs]
    while True:
        try:
            raw = input("スキャンするディレクトリのパスを入力してください: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n終了します。")
            sys.exit(0)
        if not raw:
            print("  パスが空です。もう一度入力してください。")
            continue
        p = Path(raw).expanduser().resolve()
        if not p.is_dir():
            print(f"  ディレクトリが見つかりません: {p}")
            continue
        return [p]


def confirm_yes_no(prompt):
    try:
        ans = input(prompt).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return ans in ("y", "yes")


def ask_action():
    print("\n実行するアクションを選んでください:")
    print("  1) 隔離フォルダへ移動   （復元できます・おすすめ）")
    print("  2) ゴミ箱へ送る         （復元できます）")
    print("  3) 完全削除             （復元できません）")
    print("  4) 何もしないで終了")
    while True:
        try:
            c = input("番号を入力 [1-4]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n終了します。")
            return "4"
        if c in ("1", "2", "3", "4"):
            return c
        print("  1〜4 のいずれかを入力してください。")


# ---------- 実行 ----------

def _relpath_under_roots(m, roots):
    """ファイルを、それが属するスキャンルートからの相対パスにする。"""
    mr = m.resolve()
    for r in roots:
        try:
            return mr.relative_to(r)
        except ValueError:
            continue
    return Path(m.name)  # どのルート下でもなければファイル名だけ


def _uniquify(dest):
    """同名ファイルが既にある場合に _1, _2 ... を付けて衝突を避ける。"""
    if not dest.exists():
        return dest
    i = 1
    while True:
        cand = dest.with_name(f"{dest.stem}_{i}{dest.suffix}")
        if not cand.exists():
            return cand
        i += 1


def do_quarantine(movers, qdir, roots):
    qdir.mkdir(parents=True, exist_ok=True)
    done = 0
    for m in movers:
        rel = _relpath_under_roots(m, roots)
        dest = _uniquify(qdir / rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(m), str(dest))
            done += 1
        except OSError as e:
            print(f"  ! 移動失敗: {m} ({e})", file=sys.stderr)
    print(f"\n完了: {done} 件を次のフォルダへ移動しました。")
    print(f"  {qdir}")
    print("中身を確認し、問題なければこのフォルダごと削除すれば容量が解放されます。")
    print("（元に戻すには、このフォルダの中身を元のフォルダへ戻してください）")


def do_trash(movers):
    done = 0
    for m in movers:
        if send_to_trash(m):
            done += 1
        else:
            print(f"  ! ゴミ箱送り失敗: {m}", file=sys.stderr)
    print(f"\n完了: {done} 件をゴミ箱へ送りました。")


def do_delete(movers):
    done = 0
    for m in movers:
        try:
            os.remove(m)
            done += 1
        except OSError as e:
            print(f"  ! 削除失敗: {m} ({e})", file=sys.stderr)
    print(f"\n完了: {done} 件を完全削除しました。")


def main():
    max_diff, min_size, action, dirs = parse_args()
    roots = ask_directories(dirs)
    for r in roots:
        if not r.is_dir():
            sys.exit(f"ディレクトリが存在しません: {r}")

    tmp = tempfile.NamedTemporaryFile(prefix="czkawka_image_", suffix=".json", delete=False)
    tmp.close()
    json_path = Path(tmp.name)
    print(f"\nスキャン中... ({', '.join(str(r) for r in roots)})")
    print(f"  類似判定のしきい値（max-diff）: {max_diff}  /  最小ファイルサイズ: {min_size} バイト")
    run_czkawka(roots, json_path, max_diff, min_size)
    groups = parse_groups(json_path)
    json_path.unlink(missing_ok=True)

    if not groups:
        print("類似画像は見つかりませんでした。")
        return

    # 計画（各グループ1つ残す）
    plan = []
    total = 0
    tbytes = 0
    for group in sorted(groups, key=lambda g: str(min(g, key=str))):
        keeper = choose_keeper(group, KEEP_STRATEGY)
        movers = [p for p in group if p != keeper]
        if not movers:
            continue
        plan.append((keeper, movers))
        total += len(movers)
        for m in movers:
            try:
                tbytes += m.stat().st_size
            except OSError:
                pass

    # 一覧表示
    print("\n" + "=" * 56)
    print(f"類似画像グループ: {len(plan)} 件")
    print("=" * 56)
    for i, (keeper, movers) in enumerate(plan, 1):
        print(f"\n[{i}] 残す : {keeper}  ({_size_of(keeper) / 1024:.0f} KB)")
        for m in movers:
            print(f"    対象 : {m}  ({_size_of(m) / 1024:.0f} KB)")
    mb = tbytes / (1024 * 1024)
    print("\n" + "=" * 56)
    print(f"対象の画像 {total} 件 / 解放見込み 約 {mb:.1f} MB"
          "（各グループでサイズ最大の1枚は必ず残します）")

    # アクション
    movers_all = [m for _k, ms in plan for m in ms]
    choice = action or ask_action()
    if choice == "4":
        print("何もせず終了します。")
        return
    if choice == "1":
        base = roots[0]
        qdir = base.parent / (base.name + "_duplicated")
        print(f"隔離先: {qdir}")
        do_quarantine(movers_all, qdir, roots)
    elif choice == "2":
        do_trash(movers_all)
    elif choice == "3":
        print(f"\n!!! {len(movers_all)} 件を完全削除します。ゴミ箱に入らず復元できません。 !!!")
        if confirm_yes_no("本当に削除しますか？ [y/N]: "):
            do_delete(movers_all)
        else:
            print("削除を中止しました。")


if __name__ == "__main__":
    main()
