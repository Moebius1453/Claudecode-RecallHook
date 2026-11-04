""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))
from memlib import dedup


def main():
    base = dedup.Card(7, "资料服务", "使用端口 3100", [1.0, 0.0])
    different = [
        ("资料服务", "使用端口 3200"),
        ("资料服务", "不使用端口 3100"),
        ("其他服务", "使用端口 3100"),
        ("资料服务", "使用端口 3100，新增导出功能"),
        ("资料服务", "使用端口 3100，现已停止"),
    ]
    for method in ("vector", "ngram"):
        for topic, summary in different:
            card = dedup.Card(9, topic, summary, [1.0, 0.0])
            assert dedup.find_duplicate_by(method, card, [base])[0] is None
        same = dedup.Card(9, " 资料服务 ", " 使用端口 3100 ", [0.0, 1.0])
        older = dedup.Card(2, base.topic, base.summary)
        assert dedup.find_duplicate_by(method, same, [base, older])[0] == 2
        assert dedup.find_duplicate_by(method, dedup.Card(9, "", ""), [dedup.Card(1, "", "")])[0] is None
    assert not dedup.equivalent_content(dedup.Card(1, "路径", "A/file"),
                                        dedup.Card(2, "路径", "a/file"))
    assert not dedup.equivalent_content(dedup.Card(1, "命令", "a  b"),
                                        dedup.Card(2, "命令", "a b"))
    hit, score, signal = dedup.find_duplicate_by("vector", dedup.Card(8, "新", "状态", [1, 0]), [base])
    assert hit is None and score > 0.99 and signal == "vector"
    assert dedup.find_duplicate_by("vector", dedup.Card(8, base.topic, base.summary), [base])[0] == 7
    print("PASS 内容等价防线、数值与状态保护、最早指向、空内容及相似度诊断")


if __name__ == "__main__":
    main()
