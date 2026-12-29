"""把价格表达式翻译成好懂的单价表：每一档的适用条件，以及输入、输出、每次各收多少。

只拆得开的才写成单价，拆不开的（如带最低消费）原样列出公式，不猜。
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Context, Decimal
from itertools import product
from typing import Any

from .pricing import CLOCK, SCALE, UNREPORTED, Price, PriceError, compile_price

BRANCHES_MAX = 64
ROWS_MAX = 20
# 取值有限的时间函数，直接把每个值代进去试
DOMAINS = {
    "hour": range(24),
    "minute": range(60),
    "weekday": range(7),
    "day": range(1, 32),
    "month": range(1, 13),
}
WEEKDAYS = "日一二三四五六"
# 变量 -> (名称, 单位)
LABELS = {
    "fresh": ("输入（没命中缓存）", " token"),
    "in": ("输入", " token"),
    "cr": ("输入（命中缓存）", " token"),
    "c": ("输出", " token"),
    "total_tokens": ("输入加输出", " token"),
    "characters": ("字数", " 字"),
    "items": ("条数", " 条"),
    "members": ("群人数", " 人"),
    "balance": ("余额", ""),
    "day_calls": ("今天已用", " 次"),
    "day_tokens": ("今天已用", " token"),
    "day_cost": ("今天已花", ""),
    "month_calls": ("本月已用", " 次"),
    "month_tokens": ("本月已用", " token"),
    "month_cost": ("本月已花", ""),
    "model": ("模型", ""),
    "provider": ("提供商", ""),
    "plugin": ("调用的插件", ""),
    "platform": ("平台", ""),
    "chat_type": ("会话类型", ""),
    "session": ("会话", ""),
}
CLOCK_LABELS = {
    "hour": "几点",
    "minute": "几分",
    "weekday": "星期几",
    "day": "几号",
    "month": "几月",
}
# 能写成单价的用量 -> (列名, 按多少个计, 单位)，顺序就是表格里列的顺序
COLUMNS = {
    "fresh": ("输入（没命中缓存）", 1_000_000, "/百万 token"),
    "in": ("输入", 1_000_000, "/百万 token"),
    "cr": ("输入（命中缓存）", 1_000_000, "/百万 token"),
    "c": ("输出", 1_000_000, "/百万 token"),
    "total_tokens": ("输入加输出", 1_000_000, "/百万 token"),
    "characters": ("字数", 1000, "/千字"),
    "items": ("条数", 1, "/条"),
    "": ("每次", 1, "/次"),
    "max": ("每次最低", 1, "/次"),
    "min": ("每次最高", 1, "/次"),
}
FORMULA = "formula"
_FLIP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}
_NEGATE = {"<": ">=", "<=": ">", ">": "<=", ">=": "<", "==": "!=", "!=": "=="}
_SYMBOLS = {
    "*": "×",
    "/": "÷",
    "<=": "≤",
    ">=": "≥",
    "==": "等于",
    "!=": "不等于",
    "&&": "并且",
    "||": "或者",
}
_ROUND = Context(prec=8, rounding=ROUND_HALF_EVEN)


class _TooMany(Exception):
    pass


class _Complex(Exception):
    """这一段不是「单价 × 用量」的形式。"""


def number(value: Decimal) -> str:
    text = format(_ROUND.create_decimal(value), "f")
    return (text.rstrip("0").rstrip(".") if "." in text else text) or "0"


def _tidy(text: str) -> str:
    return text.replace("） ", "）").replace(" （", "（")


def _walk(node: tuple) -> Any:
    yield node
    if node[0] == "call":
        for arg in node[2]:
            yield from _walk(arg)
    elif node[0] == "if":
        for part in node[1:]:
            yield from _walk(part)
    elif node[0] in ("unary", "binary"):
        for part in node[2:]:
            yield from _walk(part)


def _replace(node: tuple, swap: Any) -> tuple:
    """把满足条件的节点换成固定值。"""
    if (value := swap(node)) is not None:
        return ("value", value)
    if node[0] == "call":
        return ("call", node[1], tuple(_replace(x, swap) for x in node[2]))
    if node[0] == "if":
        return ("if", *(_replace(x, swap) for x in node[1:]))
    if node[0] in ("unary", "binary"):
        return (*node[:2], *(_replace(x, swap) for x in node[2:]))
    return node


def _clocks(node: tuple) -> set[tuple]:
    return {x for x in _walk(node) if x[0] == "call" and x[1] in CLOCK}


def _names(node: tuple) -> set[str]:
    return {x[1] for x in _walk(node) if x[0] == "name"}


def _branches(node: tuple) -> list[tuple[tuple, tuple]]:
    """按条件展开成一档一档，返回 [(条件和真假, 这一档的算式)]。"""
    if node[0] == "if":
        rows = []
        for truth, part in ((True, node[2]), (False, node[3])):
            rows += [(((node[1], truth), *c), n) for c, n in _branches(part)]
    elif node[0] in ("value", "name"):
        return [((), node)]
    else:
        parts = node[2] if node[0] == "call" else node[2:]
        expanded = [_branches(x) for x in parts]
        size = 1
        for x in expanded:
            size *= len(x)
        if size > BRANCHES_MAX:
            raise _TooMany
        rows = []
        for chosen in product(*expanded):
            children = tuple(n for _, n in chosen)
            made = (
                ("call", node[1], children)
                if node[0] == "call"
                else (*node[:2], *children)
            )
            rows.append((tuple(c for conds, _ in chosen for c in conds), made))
    if len(rows) > BRANCHES_MAX:
        raise _TooMany
    return rows


class _Writer:
    def __init__(self, price: Price, known: dict[str, str] | None = None) -> None:
        self.price = price
        values = {**(known or {}), **dict.fromkeys(UNREPORTED, Decimal(0))}
        self.tree = _replace(
            price._tree, lambda n: values.get(n[1]) if n[0] == "name" else None
        )

    def rows(self) -> list[tuple[str, dict[str, Decimal] | str]]:
        """每一档的条件和单价；档位太多时抛出 _TooMany。"""
        rows = []
        for conditions, node in _branches(self.tree):
            atoms = [a for c, t in conditions for a in self.conditions(c, t)]
            words = self.merge(atoms)
            if words is not None:
                rows.append(("，".join(words), self.fees(node)))
        if len(rows) > ROWS_MAX:
            raise _TooMany
        return rows

    def subject(self, name: str) -> str:
        """同一个量的不同写法归到一起；写了 cr 时 p 不含命中缓存的部分。"""
        if name == "p":
            return "fresh" if "cr" in self.price.names else "in"
        same = {"len": "in", "input_tokens": "in"}
        return same.get(name) or {"cached_tokens": "cr", "output_tokens": "c"}.get(
            name, name
        )

    def constant(self, node: tuple) -> Any:
        """不含变量和时间的算式直接算出来，否则返回 None。"""
        if _names(node) or _clocks(node):
            return None
        try:
            return self.price._visit(node, {}, None)  # type: ignore[arg-type]
        except (PriceError, ArithmeticError):
            return None

    # ---------- 单价 ----------

    def rates(self, node: tuple) -> dict[str, Decimal]:
        """拆成各项用量的单价，空字符串是固定金额；拆不开时抛出 _Complex。"""
        value = self.constant(node)
        if isinstance(value, Decimal | int | float) and not isinstance(value, bool):
            return {"": Decimal(str(value))}
        kind = node[0]
        if kind == "name":
            key = self.subject(node[1])
            if key not in COLUMNS:
                raise _Complex
            return {key: Decimal(1)}
        if kind == "call" and node[1] == "tier":
            return self.rates(node[2][1])
        if kind == "call" and node[1] == "fixed":
            scale = SCALE if self.price.per_million else Decimal(1)
            return {k: v * scale for k, v in self.rates(node[2][0]).items()}
        if kind == "unary" and node[1] in "+-":
            sign = -1 if node[1] == "-" else 1
            return {k: v * sign for k, v in self.rates(node[2]).items()}
        if kind != "binary" or node[1] not in "+-*/":
            raise _Complex
        op, left, right = node[1], self.rates(node[2]), self.rates(node[3])
        if op in "+-":
            sign = -1 if op == "-" else 1
            return {
                k: left.get(k, Decimal(0)) + right.get(k, Decimal(0)) * sign
                for k in {**left, **right}
            }
        if op == "*" and set(left) == {""}:
            left, right = right, left
        if set(right) != {""} or (op == "/" and not right[""]):
            raise _Complex
        by = right[""]
        return {k: v * by if op == "*" else v / by for k, v in left.items()}

    def fees(self, node: tuple) -> dict[str, Decimal] | str:
        """这一档各项的单价；写不成单价时返回公式。"""
        while node[0] == "call" and node[1] == "tier":
            node = node[2][1]
        if (limited := self._limited(node)) is not None:
            return limited
        try:
            rates = self.rates(node)
        except (_Complex, ArithmeticError):
            return _tidy(self.text(node))
        if any(v < 0 for v in rates.values()):
            return _tidy(self.text(node))
        scale = SCALE if self.price.per_million else Decimal(1)
        return {k: v / scale * COLUMNS[k][1] for k, v in rates.items() if v}

    def _limited(self, node: tuple) -> dict[str, Decimal] | None:
        """max(单价, 固定金额) 是最低消费，min 是封顶。"""
        if node[0] != "call" or node[1] not in ("min", "max"):
            return None
        parts = [self.fees(x) for x in node[2]]
        for inner, limit in (parts, parts[::-1]):
            if not (isinstance(inner, dict) and isinstance(limit, dict)):
                return None
            if set(limit) == {""} and set(inner) - {""} and node[1] not in inner:
                return {**inner, node[1]: limit[""]}
        return None

    # ---------- 条件 ----------

    def conditions(self, node: tuple, truth: bool) -> list[tuple]:
        """拆成同时要满足的几个小条件。"""
        clocks, names = _clocks(node), _names(node)
        if not names and len(clocks) < 2:
            found = self._try_all(node, truth, next(iter(clocks), None))
            if found is not None:
                return found
        kind = node[0]
        if kind == "unary" and node[1] == "!":
            return self.conditions(node[2], not truth)
        if kind == "binary" and node[1] in ("&&", "||"):
            if (node[1] == "&&") is truth:
                return [
                    *self.conditions(node[2], truth),
                    *self.conditions(node[3], truth),
                ]
            sides = [self.merge(self.conditions(x, truth)) for x in node[2:]]
            if [] in sides:
                return []
            sides = [x for x in sides if x is not None]
            if not sides:
                return [("never",)]
            return [("text", " 或 ".join("且".join(x) for x in sides))]
        if kind == "binary" and node[1] in _FLIP and (atom := self._compare(node)):
            name, op, value = atom
            op = op if truth else _NEGATE[op]
            if isinstance(value, str) and op in ("==", "!="):
                return [("is", name, value, op == "==")]
            if isinstance(value, Decimal) and op != "!=":
                return [("range", name, op, value)]
            if isinstance(value, Decimal):
                label, unit = LABELS[name]
                return [("text", f"{label}不是 {number(value)}{unit}")]
        if kind == "call" and node[1] == "has":
            part = self.constant(node[2][1])
            if node[2][0][0] == "name" and isinstance(part, str):
                label = LABELS[self.subject(node[2][0][1])][0]
                return [("text", f"{label}{'含' if truth else '不含'}「{part}」")]
        if kind == "binary" and node[1] in _NEGATE:
            op = node[1] if truth else _NEGATE[node[1]]
            return [("text", self.text(("binary", op, *node[2:])))]
        return [("text", ("" if truth else "不满足：") + self.text(node))]

    def _try_all(self, node: tuple, truth: bool, clock: tuple | None) -> list | None:
        """只和一个时间有关的条件，逐个值代入，得到成立的时段。"""
        domain = DOMAINS[clock[1]] if clock else (0,)
        good = set()
        for value in domain:
            tried = _replace(
                node, lambda n, v=value: Decimal(v) if n == clock else None
            )
            try:
                result = self.price._visit(tried, {}, None)  # type: ignore[arg-type]
            except (PriceError, ArithmeticError):
                return None
            if type(result) is not bool:
                return None
            if result is truth:
                good.add(value)
        if clock is None:
            return [] if good else [("never",)]
        if len(self._runs(good)) > 6:
            # 如单双号，一个个列出来反而看不懂
            return None
        zone = clock[2][0][1] or "UTC" if clock[2] else ""
        return [("time", clock[1], zone, frozenset(good))]

    def _compare(self, node: tuple) -> tuple[str, str, Any] | None:
        op, left, right = node[1:]
        if right[0] == "name":
            op, left, right = _FLIP[op], right, left
        if left[0] != "name":
            return None
        value = self.constant(right)
        if isinstance(value, int | float) and not isinstance(value, bool):
            value = Decimal(str(value))
        return (self.subject(left[1]), op, value) if value is not None else None

    def merge(self, atoms: list[tuple]) -> list[str] | None:
        """同一个量的几个条件合成一个；互相矛盾时返回 None，表示走不到这一档。"""
        times: dict[tuple, frozenset] = {}
        ranges: dict[str, dict[str, tuple[Decimal, bool]]] = {}
        equal: dict[str, str] = {}
        others: dict[str, list[str]] = {}
        texts: list[str] = []
        order: list[tuple] = []
        for atom in atoms:
            kind = atom[0]
            if kind == "never":
                return None
            if kind == "text":
                if atom[1] not in texts:
                    texts.append(atom[1])
                    order.append(atom)
                continue
            key = atom[1:3] if kind == "time" else atom[1]
            if (kind, key) not in order:
                order.append((kind, key))
            if kind == "time":
                times[key] = times.get(key, atom[3]) & atom[3]
                if not times[key]:
                    return None
            elif kind == "range":
                self._narrow(ranges.setdefault(key, {}), atom[2], atom[3])
                if self._empty(ranges[key]):
                    return None
            else:
                value, same = atom[2], atom[3]
                if key == "chat_type" and not same and value in ("group", "private"):
                    value, same = "private" if value == "group" else "group", True
                if same and equal.setdefault(key, value) != value:
                    return None
                if not same and value not in others.setdefault(key, []):
                    others[key].append(value)
                if equal.get(key) in others.get(key, []):
                    return None
        result = []
        for kind, key in order:
            if kind == "text":
                result.append(key)
            elif kind == "time":
                result.append(self._time(*key, times[key]))
            elif kind == "range":
                result.append(self._range(key, ranges[key]))
            else:
                result.append(self._equal(key, equal.get(key), others.get(key, [])))
        return [x for x in result if x]

    @staticmethod
    def _narrow(bounds: dict[str, tuple[Decimal, bool]], op: str, value: Any) -> None:
        """记下更严的上下限，(数值, 是否不含本身)。"""
        if op in (">", ">=", "=="):
            new = (value, op == ">")
            bounds["low"] = max(bounds.get("low", new), new)
        if op in ("<", "<=", "=="):
            new = (value, op == "<")
            old = bounds.get("high", new)
            bounds["high"] = min(old, new, key=lambda x: (x[0], not x[1]))

    @staticmethod
    def _empty(bounds: dict[str, tuple[Decimal, bool]]) -> bool:
        if len(bounds) < 2:
            return False
        (low, above), (high, below) = bounds["low"], bounds["high"]
        return low > high or (low == high and (above or below))

    @staticmethod
    def _range(name: str, bounds: dict[str, tuple[Decimal, bool]]) -> str:
        label, unit = LABELS[name]
        low, high = bounds.get("low"), bounds.get("high")
        if low and high and low[0] == high[0]:
            return f"{label} = {number(low[0])}{unit}"
        parts = []
        if low:
            parts.append(f"{'>' if low[1] else '≥'} {number(low[0])}")
        if high:
            parts.append(f"{'<' if high[1] else '≤'} {number(high[0])}")
        return f"{label} {' 且 '.join(parts)}{unit}"

    @staticmethod
    def _equal(name: str, value: str | None, others: list[str]) -> str:
        if name == "chat_type" and value in ("group", "private"):
            return "群聊" if value == "group" else "私聊"
        if name == "plugin":
            if value is not None:
                return f"插件 {value} 调用" if value else "主对话"
            named = [x for x in others if x]
            text = "插件调用" if "" in others else ""
            if named:
                text += ("，" if text else "") + f"不是插件 {'、'.join(named)}"
            return text
        label = LABELS[name][0]
        if value is not None:
            return f"{label}是 {value or '空'}"
        return f"{label}不是 {'、'.join(x or '空' for x in others)}"

    @staticmethod
    def _runs(values: Any) -> list[list[int]]:
        """连续的数合成一段。"""
        runs: list[list[int]] = []
        for value in sorted(values):
            if runs and runs[-1][1] == value - 1:
                runs[-1][1] = value
            else:
                runs.append([value, value])
        return runs

    @classmethod
    def _time(cls, name: str, zone: str, values: frozenset) -> str:
        domain = DOMAINS[name]
        if len(values) == len(domain):
            return ""
        runs = cls._runs(values)
        # 跨过零点、跨过周日的连成一段
        around = len(runs) > 1 and runs[0][0] == 0 and runs[-1][1] == domain[-1]
        if around and name in ("hour", "weekday"):
            runs[-1][1] = runs.pop(0)[1]
        parts = []
        for low, high in runs:
            if name == "hour":
                after = "次日 " if high < low else ""
                parts.append(
                    f"{low} 点～{after}{high + 1} 点"
                    if after
                    else f"{low}～{high + 1} 点"
                )
            elif name == "weekday":
                days = [x % 7 for x in range(low, high + (8 if high < low else 1))]
                names = [f"周{WEEKDAYS[x]}" for x in days]
                parts.append(
                    f"{names[0]}～{names[-1]}" if len(names) > 2 else "、".join(names)
                )
            else:
                unit = {"minute": " 分", "day": " 号", "month": " 月"}[name]
                parts.append(f"{low}{f'～{high}' if high > low else ''}{unit}")
        where = {"": "", "Asia/Shanghai": "（北京时间）"}.get(zone, f"（{zone}）")
        return "、".join(parts) + where

    # ---------- 写成文字 ----------

    def text(self, node: tuple, inner: bool = False) -> str:
        kind = node[0]
        if kind == "value":
            if isinstance(node[1], Decimal):
                return number(node[1])
            return f"「{node[1]}」" if isinstance(node[1], str) else str(node[1])
        if kind == "name":
            return LABELS[self.subject(node[1])][0]
        if kind == "unary":
            sign = {"!": "不满足 ", "-": "-", "+": ""}[node[1]]
            return sign + self.text(node[2], True)
        if kind == "binary":
            left, right = self.text(node[2], True), self.text(node[3], True)
            if node[1] == "%":
                return f"{left} 除以 {right} 的余数"
            made = f"{left} {_SYMBOLS.get(node[1], node[1])} {right}"
            return f"（{made}）" if inner else made
        if kind == "if":
            made = (
                f"{self.text(node[1], True)} 时 {self.text(node[2], True)}，"
                f"否则 {self.text(node[3], True)}"
            )
            return f"（{made}）" if inner else made
        name, args = node[1], node[2]
        if name == "tier":
            return self.text(args[1], inner)
        if name in CLOCK:
            return CLOCK_LABELS[name]
        parts = [self.text(x) for x in args]
        if name == "fixed":
            return f"固定 {self.text(args[0], True)}"
        if name == "has":
            return f"{parts[0]}含{parts[1]}"
        if name in ("min", "max"):
            return (
                f"「{parts[0]}」和「{parts[1]}」取{'小' if name == 'min' else '大'}的"
            )
        label = {"abs": "绝对值", "ceil": "向上取整", "floor": "向下取整"}[name]
        return f"{label}（{parts[0]}）"


def describe(source: str) -> dict[str, Any]:
    """返回 {summary, columns, rows, notes}；rows 的每一行是 [条件, 各列的价格…]。"""
    if not source.strip():
        return {"summary": "免费", "columns": [], "rows": [], "notes": []}
    price = compile_price(source)
    writer, notes = _Writer(price), []
    if price.names & UNREPORTED:
        names = "、".join(sorted(price.names & UNREPORTED))
        notes.append(f"AstrBot 没有单独统计 {names}，这几项按 0 计算")
    try:
        rows = writer.rows()
    except _TooMany:
        notes.insert(0, "档位较多，未全部列出，可以用试算查看具体金额")
        return {"summary": "按表达式计价", "columns": [], "rows": [], "notes": notes}
    return _table(price, rows, notes)


def _table(price: Price, rows: list[tuple[str, Any]], notes: list[str]) -> dict:
    fees = [x for _, x in rows]
    used = {k for x in fees if isinstance(x, dict) for k in x}
    keys = [k for k in COLUMNS if k in used]
    formula = any(isinstance(x, str) for x in fees)
    if formula and price.per_million:
        notes.append("公式的结果除以 100 万才是价格，写着「固定」的金额除外")
    if not keys and not formula:
        keys = [""]

    def cell(row: Any, key: str) -> str:
        if isinstance(row, str):
            return row if key == FORMULA else "—"
        if not row:
            return "免费"
        if key in row:
            return number(row[key]) + COLUMNS[key][2]
        # 写了 cr 时 p 不含缓存，这一档没提到缓存就是不收
        return "免费" if key == "cr" and "fresh" in row else "—"

    shown = [*keys, *([FORMULA] if formula else [])]
    if formula:
        summary = fees[0] if len(rows) == 1 else "按公式计价"
    elif not used:
        summary = "免费"
    else:
        summary = _summary(keys, fees)
    if len(rows) > 1 and summary != "免费":
        summary = f"{len(rows)} 档：{summary}"
    titles = [COLUMNS[k][0] if k != FORMULA else "计算公式" for k in shown]
    return {
        "summary": summary,
        "columns": titles,
        "rows": [[c or "所有情况", *(cell(f, k) for k in shown)] for c, f in rows],
        "notes": notes,
    }


def _summary(keys: list[str], fees: list[dict[str, Decimal]]) -> str:
    """收起时的一行字，有几档时写出最低和最高。"""

    def span(key: str) -> str:
        values = [x.get(key, Decimal(0)) for x in fees]
        low, high = number(min(values)), number(max(values))
        return low if low == high else f"{low}～{high}"

    tokens = [k for k in keys if COLUMNS[k][1] == 1_000_000]
    parts = []
    if tokens:
        names = "，".join(f"{COLUMNS[k][0]} {span(k)}" for k in tokens)
        parts.append(f"{names}（每百万 token）")
    words = {"characters": "每千字", "items": "每条", "": "每次"}
    words |= {"max": "每次最低", "min": "每次最高"}
    parts += [f"{words[k]} {span(k)}" for k in keys if k not in tokens]
    return _tidy("，".join(parts))


# 发给群友看的单价：名称，后面三项是按百万 token 计的
_TOKEN_WORDS = {"fresh": "输入", "in": "输入", "cr": "命中缓存", "c": "输出"}
_TOKEN_WORDS["total_tokens"] = "输入加输出"
_UNIT_WORDS = {"characters": "每千字", "items": "每条", "": "每次"}
_UNIT_WORDS |= {"max": "每次最低", "min": "每次最高"}


def outline(source: str, rate: float, known: dict[str, str]) -> list[str]:
    """发给群友看的实际价格，每档一行，已经乘好倍率；不收费时为空。

    known 是这个会话固定不变的信息。先代进去，别的群的单独定价就不会显示出来。
    """
    by = Decimal(str(rate))
    if not source.strip() or not by:
        return []
    price = compile_price(source)
    try:
        rows = _Writer(price, known).rows()
    except _TooMany:
        return ["价格的档位较多，具体金额请看账单"]
    lines = []
    for condition, fees in rows:
        if isinstance(fees, str):
            text = f"（{fees}）" + (" ÷ 100 万" if price.per_million else "")
            text = f"按公式计算，{text}{f' × {number(by)}' if by != 1 else ''} 元"
            if price.per_million and "固定" in fees:
                text += "（写着「固定」的不除以 100 万）"
        else:
            text = _amounts({k: v * by for k, v in fees.items()})
        lines.append(f"{condition}：{text}" if condition else text)
    return [] if all(not fees for _, fees in rows) else lines


def _amounts(fees: dict[str, Decimal]) -> str:
    if not fees:
        return "免费"
    tokens = [f"{w} {number(fees[k])} 元" for k, w in _TOKEN_WORDS.items() if k in fees]
    if "fresh" in fees and "cr" not in fees:
        tokens.append("命中缓存免费")
    parts = [f"每百万 token {'，'.join(tokens)}"] if tokens else []
    parts += [f"{w} {number(fees[k])} 元" for k, w in _UNIT_WORDS.items() if k in fees]
    return "；".join(parts)
