"""事务语句不得写在循环里（静态守卫，2026-12-12）。

`BEGIN` / `BEGIN IMMEDIATE` 在一个连接块里只能执行一次：写进循环后第二轮就报
「cannot start a transaction within a transaction」。`Repository.mark_duplicates` 踩中过——
接口参数一直是列表，只是旧界面每次只传一条，从 11 月上线到去重改成整组标记才暴露（一次标两条即 500）。
同类缺陷靠用例很难全覆盖（每个带循环的写库方法都得构造「循环两轮以上」的数据），这里直接扫 AST。
"""
import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
PACKAGE = Path(__file__).resolve().parents[1] / 'jobscope'


def _begins_inside_loop():
    """返回 [(文件, 行号, 函数名)]：事务语句在 For / While 里，且该循环与语句同处一个 with 连接块。"""
    found = []
    for path in sorted(PACKAGE.rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'))
        functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for func in functions:
            parents = {child: node for node in ast.walk(func) for child in ast.iter_child_nodes(node)}
            for call in ast.walk(func):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == 'execute'):
                    continue
                first = call.args[0] if call.args else None
                sql = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else ''
                if not str(sql).strip().upper().startswith('BEGIN'):
                    continue
                node, loop = call, None
                while node in parents:
                    node = parents[node]
                    loop = loop or node if isinstance(node, (ast.For, ast.AsyncFor, ast.While)) else loop
                    if isinstance(node, (ast.With, ast.AsyncWith)):
                        if loop is not None:
                            found.append((path.relative_to(PACKAGE.parent).as_posix(), call.lineno, func.name))
                        break
    return found


def test_no_transaction_statement_inside_a_loop():
    assert _begins_inside_loop() == [], '事务语句写在循环里：第二轮就会报 cannot start a transaction within a transaction'
