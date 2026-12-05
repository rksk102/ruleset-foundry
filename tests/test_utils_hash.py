import pytest
import utils


def products(root):
    txt = root / "merged-rules"
    mrs = root / "merged-rules-mrs"
    txt.mkdir()
    mrs.mkdir()
    (mrs / "rules.mrs").write_bytes(b"MRS-1")
    return txt, mrs


class TestCombinedHashIncludesPath:
    @pytest.mark.parametrize("kind", ["txt", "mrs"], ids=["txt-rename", "mrs-rename"])
    def test_rename_changes_hash(self, work_dir, kind):
        txt, mrs = products(work_dir)
        if kind == "txt":
            source = txt / "a.txt"
            source.write_text("# h\na.com\n", encoding="utf-8")
            target = txt / "z.txt"
            expected_counts = (1, 1)
        else:
            source = mrs / "rules.mrs"
            target = mrs / "other.mrs"
            expected_counts = (0, 1)
        first, c1, c2 = utils.combined_products_hash(str(txt), str(mrs))

        source.rename(target)
        second, c1_after, c2_after = utils.combined_products_hash(str(txt), str(mrs))

        assert first != second
        assert (c1, c2) == (c1_after, c2_after) == expected_counts

    def test_relative_subdir_changes_hash(self, work_dir):
        txt, mrs = products(work_dir)
        (txt / "sub").mkdir()
        source = txt / "sub" / "a.txt"
        source.write_text("a.com\n", encoding="utf-8")
        first, c1, _c2 = utils.combined_products_hash(str(txt), str(mrs))
        assert c1 == 1

        source.rename(txt / "a.txt")
        second, _c1, _c2 = utils.combined_products_hash(str(txt), str(mrs))

        assert first != second
