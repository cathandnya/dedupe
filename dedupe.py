#!/usr/bin/env python3
"""
対話式・完全一致重複ファイル整理ツール（czkawka_cli を使用）。

使い方:
  python3 dedupe.py [--min-size BYTES] [スキャンするディレクトリ ...]
    - 引数でディレクトリを渡せば、そのまま起動してスキャンします。
    - 引数を省略すると、起動後にパスの入力を求めます。

オプション:
  --min-size BYTES   検出対象とする最小ファイルサイズ（バイト）。
                     省略時は 1（= すべてのサイズを対象）。
                     czkawka 自体のデフォルトは 8192 で、これを指定しないと
                     8KB 未満のファイル（小さな画像・アイコン等）は黙って無視されます。

流れ:
  ディレクトリ指定 → スキャン → 重複の一覧表示 → アクション選択 → 実行
  （完全削除を選んだときだけ、最後に y/n の確認があります）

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
from datetime import datetime
from pathlib import Path

CZKAWKA_BIN = os.environ.get("CZKAWKA_BIN", "czkawka_cli")
KEEP_STRATEGY = "shortest-path"   # 各グループで「パスが最短」のものを残す


# ---------- czkawka 実行 & 結果パース ----------

def run_czkawka(roots, json_path, min_size=1):
    """czkawka_cli dup（HASH＝完全一致）を実行し、結果を pretty JSON で書き出す。"""
    cmd = [CZKAWKA_BIN, "dup",
           "-d", *[str(r) for r in roots],
           "-s", "HASH",
           "-m", str(min_size),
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
    """JSONを再帰走査し、'path'を持つオブジェクトの配列を重複グループとして拾う。"""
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


def choose_keeper(group, strategy):
    if strategy == "oldest":
        return min(group, key=lambda p: p.stat().st_mtime)
    if strategy == "newest":
        return max(group, key=lambda p: p.stat().st_mtime)
    if strategy == "alpha":
        return min(group, key=lambda p: str(p))
    return min(group, key=lambda p: (len(str(p)), str(p)))  # shortest-path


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
    """コマンドライン引数を (min_size, [ディレクトリ...]) に分解する。"""
    min_size = 1
    dirs = []
    argv = sys.argv[1:]
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--min-size":
            if i + 1 >= len(argv):
                sys.exit("--min-size には値（バイト数）が必要です。")
            min_size = _parse_min_size(argv[i + 1])
            i += 2
            continue
        if a.startswith("--min-size="):
            min_size = _parse_min_size(a.split("=", 1)[1])
            i += 1
            continue
        if a.startswith("-"):
            sys.exit(f"不明なオプションです: {a}")
        dirs.append(a)
        i += 1
    return min_size, dirs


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
    min_size, dirs = parse_args()
    roots = ask_directories(dirs)
    for r in roots:
        if not r.is_dir():
            sys.exit(f"ディレクトリが存在しません: {r}")

    tmp = tempfile.NamedTemporaryFile(prefix="czkawka_dup_", suffix=".json", delete=False)
    tmp.close()
    json_path = Path(tmp.name)
    print(f"\nスキャン中... ({', '.join(str(r) for r in roots)})")
    print(f"  検出対象の最小ファイルサイズ: {min_size} バイト")
    run_czkawka(roots, json_path, min_size)
    groups = parse_groups(json_path)
    json_path.unlink(missing_ok=True)

    if not groups:
        print("完全一致の重複は見つかりませんでした。")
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
    print(f"完全一致の重複グループ: {len(plan)} 件")
    print("=" * 56)
    for i, (keeper, movers) in enumerate(plan, 1):
        print(f"\n[{i}] 残す : {keeper}")
        for m in movers:
            print(f"    対象 : {m}")
    mb = tbytes / (1024 * 1024)
    print("\n" + "=" * 56)
    print(f"対象の重複 {total} 件 / 解放見込み 約 {mb:.1f} MB（各グループ1つは必ず残します）")

    # アクション
    movers_all = [m for _k, ms in plan for m in ms]
    choice = ask_action()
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
