"""dedupe.py のエンドツーエンドテスト。

本物の czkawka_cli を呼び出し、dedupe.py をサブプロセスとして起動して、
スキャン → アクション実行 までの一連の動作をファイルシステムの結果で検証する。

仕組み:
  tests/fixtures/ にある各 *.JPG（または *.jpg）を「元画像」として扱い、
  ImageMagick で JPEG 品質を変えた 3 枚（large / mid / small）をテスト実行時に
  生成する。この 3 枚は同じ写真なので類似画像グループになるはずで、別の写真を
  1 枚加えて「巻き込まれないこと」も確認する。

  fixtures に写真を追加すれば、その写真ぶんのテストケースが自動的に増える。

前提:
  - czkawka_cli が PATH 上にあること（または環境変数 CZKAWKA_BIN）。
  - magick（ImageMagick）が PATH 上にあること。
  - tests/fixtures/ に元画像が 2 枚以上あること。
  いずれかが欠けている場合、該当テストは skip される。

実行:
  python3 -m unittest tests.test_e2e -v
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEDUPE = REPO_ROOT / "dedupe.py"
FIXTURES = Path(__file__).resolve().parent / "fixtures"

CZKAWKA_BIN = os.environ.get("CZKAWKA_BIN", "czkawka_cli")

# 元画像から生成する品質違い 3 枚。品質が高いほどファイルサイズが大きくなるため、
# large がサイズ最大（＝ keeper になるべきファイル）、small がサイズ最小になる。
VARIANTS = {"a_large.jpg": 95, "a_mid.jpg": 70, "a_small.jpg": 45}


def _czkawka_available():
    return shutil.which(CZKAWKA_BIN) is not None


def _magick_available():
    return shutil.which("magick") is not None


def _source_images():
    """fixtures 内の元画像（jpg/jpeg/png）をソート済みで返す。"""
    if not FIXTURES.is_dir():
        return []
    exts = {".jpg", ".jpeg", ".png"}
    return sorted(p for p in FIXTURES.iterdir()
                  if p.is_file() and p.suffix.lower() in exts)


def _run_dedupe(args, stdin_text, timeout=180):
    """dedupe.py をサブプロセスで起動し、(returncode, stdout, stderr) を返す。"""
    proc = subprocess.run(
        [sys.executable, str(DEDUPE), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout, proc.stderr


@unittest.skipUnless(_czkawka_available(), f"czkawka_cli が見つからない（{CZKAWKA_BIN}）")
@unittest.skipUnless(_magick_available(), "magick（ImageMagick）が見つからない")
@unittest.skipUnless(len(_source_images()) >= 2,
                     f"元画像が 2 枚以上必要（{FIXTURES} に配置）")
class E2EScanTest(unittest.TestCase):
    """fixtures の各写真ごとに、スキャン〜各アクションをE2E検証する。

    test_per_image_* は fixtures の写真ごとに動的に追加される（クラス定義の下を参照）。
    """

    def _build_scan_dir(self, source):
        """source 写真から品質違い 3 枚 + 別写真 1 枚を置いた scan_dir を作る。

        戻り値: (tmp_root, scan_dir, other_name)
        """
        tmp = Path(tempfile.mkdtemp(prefix="dedupe_e2e_"))
        scan_dir = tmp / "images"
        scan_dir.mkdir()
        # 品質違い 3 枚を生成（同じ写真 → 類似グループになる）
        for name, quality in VARIANTS.items():
            subprocess.run(
                ["magick", str(source), "-quality", str(quality),
                 str(scan_dir / name)],
                check=True, capture_output=True,
            )
        # 別の写真を 1 枚加える（グループに巻き込まれないことの確認用）
        others = [p for p in _source_images() if p != source]
        other_name = "other.jpg"
        subprocess.run(
            ["magick", str(others[0]), "-quality", "90",
             str(scan_dir / other_name)],
            check=True, capture_output=True,
        )
        return tmp, scan_dir, other_name

    def _cleanup(self, tmp, scan_dir):
        shutil.rmtree(tmp, ignore_errors=True)
        # 隔離アクションが scan_dir の隣に作るフォルダも掃除する。
        qdir = scan_dir.parent / (scan_dir.name + "_duplicated")
        shutil.rmtree(qdir, ignore_errors=True)

    @staticmethod
    def _scan_args(scan_dir):
        # Blockhash を使うため max-diff はデフォルト（5）のままで品質違いを拾える。
        # min-size 1 で、生成画像が最小サイズ閾値に弾かれないようにする。
        return ["--min-size", "1", str(scan_dir)]

    def _check_one_image(self, source):
        """1 枚の元画像について、アクション 1/3/4 を順に検証する。"""
        # --- アクション4: 何もしない ---
        tmp, scan_dir, other = self._build_scan_dir(source)
        try:
            before = sorted(p.name for p in scan_dir.iterdir())
            rc, out, err = _run_dedupe(self._scan_args(scan_dir), "4\n")
            self.assertEqual(rc, 0, f"[{source.name}] 異常終了: {err}")
            self.assertIn("類似画像グループ", out,
                          f"[{source.name}] グループが検出されていない:\n{out}")
            after = sorted(p.name for p in scan_dir.iterdir())
            self.assertEqual(before, after,
                             f"[{source.name}] アクション4なのにファイルが変化した")
        finally:
            self._cleanup(tmp, scan_dir)

        # --- アクション1: 隔離（サイズ最大が残り、他2枚が隔離される）---
        tmp, scan_dir, other = self._build_scan_dir(source)
        try:
            rc, out, err = _run_dedupe(self._scan_args(scan_dir), "1\n")
            self.assertEqual(rc, 0, f"[{source.name}] 異常終了: {err}")

            remaining = {p.name for p in scan_dir.iterdir()}
            self.assertIn("a_large.jpg", remaining,
                          f"[{source.name}] サイズ最大の画像が残っていない")
            self.assertIn(other, remaining,
                          f"[{source.name}] 無関係画像が消えている")
            self.assertNotIn("a_mid.jpg", remaining,
                             f"[{source.name}] 整理対象 a_mid が残っている")
            self.assertNotIn("a_small.jpg", remaining,
                             f"[{source.name}] 整理対象 a_small が残っている")

            qdir = scan_dir.parent / (scan_dir.name + "_duplicated")
            self.assertTrue(qdir.is_dir(),
                            f"[{source.name}] 隔離フォルダが作られていない")
            quarantined = {p.name for p in qdir.rglob("*") if p.is_file()}
            self.assertEqual(quarantined, {"a_mid.jpg", "a_small.jpg"},
                             f"[{source.name}] 隔離されたファイルが想定と違う: {quarantined}")
        finally:
            self._cleanup(tmp, scan_dir)

        # --- --action quarantine: 入力なしでアクション1と同じ結果になる ---
        tmp, scan_dir, other = self._build_scan_dir(source)
        try:
            rc, out, err = _run_dedupe(
                ["--action", "quarantine", *self._scan_args(scan_dir)], "")
            self.assertEqual(rc, 0, f"[{source.name}] 異常終了: {err}")
            remaining = {p.name for p in scan_dir.iterdir()}
            self.assertEqual(remaining, {"a_large.jpg", other},
                             f"[{source.name}] --action quarantine 後に残ったファイルが想定と違う: {remaining}")
            qdir = scan_dir.parent / (scan_dir.name + "_duplicated")
            quarantined = {p.name for p in qdir.rglob("*") if p.is_file()}
            self.assertEqual(quarantined, {"a_mid.jpg", "a_small.jpg"},
                             f"[{source.name}] 隔離されたファイルが想定と違う: {quarantined}")
        finally:
            self._cleanup(tmp, scan_dir)

        # --- アクション3: 完全削除（n で中止 → y で削除）---
        tmp, scan_dir, other = self._build_scan_dir(source)
        try:
            before = sorted(p.name for p in scan_dir.iterdir())
            rc, out, err = _run_dedupe(self._scan_args(scan_dir), "3\nn\n")
            self.assertEqual(rc, 0, f"[{source.name}] 異常終了: {err}")
            self.assertIn("中止", out, f"[{source.name}] 中止メッセージが出ていない")
            after = sorted(p.name for p in scan_dir.iterdir())
            self.assertEqual(before, after,
                             f"[{source.name}] 削除を中止したのにファイルが変化した")

            rc, out, err = _run_dedupe(self._scan_args(scan_dir), "3\ny\n")
            self.assertEqual(rc, 0, f"[{source.name}] 異常終了: {err}")
            remaining = {p.name for p in scan_dir.iterdir()}
            self.assertEqual(remaining, {"a_large.jpg", other},
                             f"[{source.name}] 削除後に残ったファイルが想定と違う: {remaining}")
        finally:
            self._cleanup(tmp, scan_dir)


# fixtures の写真ごとに test_per_image_<名前> を動的に生成する。
def _make_test(source):
    def test(self):
        self._check_one_image(source)
    test.__doc__ = f"{source.name}: 品質違い3枚の検出と各アクションを検証"
    return test


for _src in _source_images():
    _safe = _src.stem.replace("-", "_").replace(" ", "_")
    setattr(E2EScanTest, f"test_per_image_{_safe}", _make_test(_src))


@unittest.skipUnless(_czkawka_available(), f"czkawka_cli が見つからない（{CZKAWKA_BIN}）")
class E2ENoSimilarTest(unittest.TestCase):
    """類似画像が無い場合のE2E（czkawka のみ必要、画像不要）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dedupe_e2e_empty_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_empty_directory(self):
        """空ディレクトリ: 「見つかりませんでした」で正常終了すること。"""
        rc, out, err = _run_dedupe(
            ["--min-size", "1", str(self.tmp)], stdin_text="")
        self.assertEqual(rc, 0, f"異常終了: {err}")
        self.assertIn("見つかりませんでした", out, f"想定の出力でない: {out}")


class CliArgsTest(unittest.TestCase):
    """引数のバリデーション（czkawka も画像も不要）。"""

    def test_invalid_max_diff_rejected(self):
        rc, out, err = _run_dedupe(["--max-diff", "99", "/tmp"], stdin_text="")
        self.assertEqual(rc, 1)
        self.assertIn("--max-diff", out + err)

    def test_invalid_min_size_rejected(self):
        rc, out, err = _run_dedupe(["--min-size", "abc", "/tmp"], stdin_text="")
        self.assertEqual(rc, 1)
        self.assertIn("--min-size", out + err)

    def test_unknown_option_rejected(self):
        rc, out, err = _run_dedupe(["--bogus", "/tmp"], stdin_text="")
        self.assertEqual(rc, 1)
        self.assertIn("不明なオプション", out + err)

    def test_invalid_action_rejected(self):
        rc, out, err = _run_dedupe(["--action", "delete", "/tmp"], stdin_text="")
        self.assertEqual(rc, 1)
        self.assertIn("--action", out + err)

    def test_missing_directory_rejected(self):
        rc, out, err = _run_dedupe(["/nonexistent/path/xyz"], stdin_text="")
        self.assertEqual(rc, 1)
        self.assertIn("ディレクトリが存在しません", out + err)


if __name__ == "__main__":
    unittest.main()
