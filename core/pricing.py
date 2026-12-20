"""模型价格表达式：语法和 NewAPI 的计费表达式一致，只用自己的解析器，不执行代码。

金额在内部用整数保存，1 个单位等于 1000000。
"""

from __future__ import annotations

import ast
import operator
import re
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from .schema import ConfigError

SCALE = Decimal(1_000_000)
MONEY_MAX = 10**15

# 按百万计价的 token 变量。最后一行 AstrBot 没有分开统计，按 0 算，方便直接粘贴 NewAPI 的表达式
TOKENS = {"p", "c", "len", "cr"}
UNREPORTED = {"cc", "cc1h", "img", "img_cr", "img_o", "ai", "ao"}
USAGE = {"input_tokens", "output_tokens", "cached_tokens", "total_tokens"}
FACTS = {
    "characters",
    "items",
    "model",
    "provider",
    "plugin",
    "platform",
    "chat_type",
    "session",
    "members",
    "balance",
    "day_calls",
    "day_tokens",
    "day_cost",
    "month_calls",
    "month_tokens",
    "month_cost",
}
NAMES = TOKENS | UNREPORTED | USAGE | FACTS
CLOCK = ("hour", "minute", "weekday", "month", "day")
# 函数 -> (最少参数, 最多参数)
FUNCTIONS = {
    "tier": (2, 2),
    "fixed": (1, 1),
    "has": (2, 2),
    "min": (2, 2),
    "max": (2, 2),
    "abs": (1, 1),
    "ceil": (1, 1),
    "floor": (1, 1),
    **dict.fromkeys(CLOCK, (0, 1)),
}
_LEXER = re.compile(
    r"""\s+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'"""
    r"""|[A-Za-z_][A-Za-z_0-9]*|&&|\|\||==|!=|<=|>=|[()+*/%!,?:<>-]"""
)
_PRECEDENCE = {
    "||": 1,
    "&&": 2,
    "==": 3,
    "!=": 3,
    "<": 4,
    "<=": 4,
    ">": 4,
    ">=": 4,
    "+": 5,
    "-": 5,
    "*": 6,
    "/": 6,
    "%": 6,
}
_COMPARE = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}
_MATH = {
    "+": operator.add,
    "-": operator.sub,
    "*": operator.mul,
    "/": operator.truediv,
    "%": operator.mod,
}


class PriceError(ConfigError):
    """表达式写错了或算不出来，消息可以直接展示。"""


def units(value: Any) -> int:
    """金额转成内部整数，保留六位小数。"""
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or not 0 <= amount * SCALE <= MONEY_MAX:
            raise ValueError
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        raise PriceError("金额应在 0～1000000000 之间，最多六位小数") from None
    return int((amount * SCALE).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def money(value: int) -> str:
    text = format(Decimal(value) / SCALE, ".6f")
    return text.rstrip("0").rstrip(".")


def _number(value: Any) -> Decimal:
    if type(value) not in (int, float, Decimal):
        raise PriceError("计算时需要数字，检查一下变量的类型")
    result = Decimal(str(value))
    if not result.is_finite() or abs(result) > Decimal("1e18"):
        raise PriceError("价格表达式的数值太大")
    return result


def _boolean(value: Any) -> bool:
    if type(value) is not bool:
        raise PriceError("条件应该是比较或判断，例如 len <= 32000")
    return value


class Price:
    """编译好的价格表达式。"""

    def __init__(self, source: str) -> None:
        self.source = source.strip()
        text = self.source.removeprefix("v1:").strip()
        if not text or len(text) > 6000:
            raise PriceError("价格表达式是空的或者太长")
        self._tokens: list[str] = []
        position = 0
        for match in _LEXER.finditer(text):
            if match.start() != position:
                break
            position = match.end()
            if not match.group().isspace():
                self._tokens.append(match.group())
        if position != len(text):
            raise PriceError(f"看不懂「{text[position : position + 12]}」")
        if len(self._tokens) > 512:
            raise PriceError("价格表达式太复杂")
        self._index = 0
        self.names: set[str] = set()
        self._tree = self._parse(0, 0)
        if self._index != len(self._tokens):
            raise PriceError(f"「{self._tokens[self._index]}」的位置不对")
        # 用到 token 变量时，普通数字是每百万 token 的价格
        self.per_million = bool(self.names & (TOKENS | UNREPORTED))
        self.needs_tokens = bool(self.names & (TOKENS | UNREPORTED | USAGE))

    # ---------- 解析 ----------

    def _peek(self) -> str:
        return self._tokens[self._index] if self._index < len(self._tokens) else ""

    def _take(self, expected: str = "") -> str:
        token = self._peek()
        if not token:
            raise PriceError("价格表达式没有写完")
        if expected and token != expected:
            raise PriceError(f"「{token}」前面少了「{expected}」")
        self._index += 1
        return token

    def _parse(self, minimum: int, depth: int) -> tuple:
        if depth > 60:
            raise PriceError("价格表达式嵌套太深")
        left = self._operand(depth)
        while (op := self._peek()) in _PRECEDENCE and _PRECEDENCE[op] >= minimum:
            self._take()
            left = ("binary", op, left, self._parse(_PRECEDENCE[op] + 1, depth + 1))
        if minimum == 0 and self._peek() == "?":
            self._take()
            yes = self._parse(0, depth + 1)
            self._take(":")
            left = ("if", left, yes, self._parse(0, depth + 1))
        return left

    def _operand(self, depth: int) -> tuple:
        token = self._take()
        if token in ("+", "-", "!"):
            return ("unary", token, self._parse(7, depth + 1))
        if token == "(":
            inner = self._parse(0, depth + 1)
            self._take(")")
            return inner
        if token[0] in "\"'":
            try:
                return ("value", ast.literal_eval(token))
            except (ValueError, SyntaxError):
                raise PriceError("引号里的内容写错了") from None
        if token in ("true", "false"):
            return ("value", token == "true")
        if token[0].isdigit() or token[0] == ".":
            return ("value", _number(Decimal(token)))
        if not re.fullmatch(r"[A-Za-z_]\w*", token, re.A):
            raise PriceError(f"「{token}」的位置不对")
        if self._peek() != "(":
            if token not in NAMES:
                raise PriceError(f"没有「{token}」这个变量")
            self.names.add(token)
            return ("name", token)
        return self._call(token, depth)

    def _call(self, name: str, depth: int) -> tuple:
        if name not in FUNCTIONS:
            raise PriceError(f"没有「{name}()」这个函数")
        self._take("(")
        args: list[tuple] = []
        while self._peek() != ")":
            if args:
                self._take(",")
            args.append(self._parse(0, depth + 1))
        self._take(")")
        low, high = FUNCTIONS[name]
        if not low <= len(args) <= high:
            raise PriceError(f"「{name}()」的参数个数不对")
        if name in CLOCK and args:
            if args[0][0] != "value" or not isinstance(args[0][1], str):
                raise PriceError(f'时区要写在引号里，例如 {name}("Asia/Shanghai")')
            _zone(args[0][1])
        return ("call", name, tuple(args))

    # ---------- 计算 ----------

    def cost(self, facts: dict[str, Any], now: datetime, rate: float = 1) -> int:
        """按实际用量算出这次调用的金额，再乘以会话的倍率。"""
        values = {**dict.fromkeys(UNREPORTED, 0), **facts}
        if (total := values.get("input_tokens")) is not None:
            values["len"] = total
            cached = values.get("cached_tokens") or 0
            values["cr"] = cached
            # 缓存单独定价时，p 只算没命中缓存的部分
            values["p"] = max(0, total - cached) if "cr" in self.names else total
        if (output := values.get("output_tokens")) is not None:
            values["c"] = output
        try:
            result = _number(self._visit(self._tree, values, now))
            result *= _number(rate)
            return units(result / SCALE if self.per_million else result)
        except PriceError:
            raise
        except (ArithmeticError, TypeError, ValueError, RecursionError) as exc:
            raise PriceError("价格算不出来，检查一下除数和类型") from exc

    def _visit(self, node: tuple, values: dict[str, Any], now: datetime) -> Any:
        kind = node[0]
        if kind == "value":
            return node[1]
        if kind == "name":
            if values.get(node[1]) is None:
                raise PriceError(f"这个模型没有「{node[1]}」的数据")
            return values[node[1]]
        if kind == "if":
            chosen = _boolean(self._visit(node[1], values, now))
            return self._visit(node[2] if chosen else node[3], values, now)
        if kind == "unary":
            value = self._visit(node[2], values, now)
            if node[1] == "!":
                return not _boolean(value)
            return -_number(value) if node[1] == "-" else _number(value)
        if kind == "binary":
            return self._binary(node, values, now)
        return self._function(
            node[1], [self._visit(arg, values, now) for arg in node[2]], now
        )

    def _binary(self, node: tuple, values: dict[str, Any], now: datetime) -> Any:
        op, left, right = node[1], self._visit(node[2], values, now), node[3]
        if op in ("&&", "||"):
            if _boolean(left) is (op == "||"):
                return left
            return _boolean(self._visit(right, values, now))
        right = self._visit(right, values, now)
        numeric = all(type(x) in (int, float, Decimal) for x in (left, right))
        if numeric:
            left, right = _number(left), _number(right)
        if op in ("==", "!="):
            return (type(left) is type(right) and left == right) is (op == "==")
        if op in _COMPARE:
            if not numeric and not (isinstance(left, str) and isinstance(right, str)):
                raise PriceError("比较的两边类型不一样")
            return _COMPARE[op](left, right)
        return _number(_MATH[op](_number(left), _number(right)))

    def _function(self, name: str, args: list[Any], now: datetime) -> Any:
        if name == "tier":
            if not isinstance(args[0], str):
                raise PriceError("tier() 的第一个参数是档位名，要写在引号里")
            return _number(args[1])
        if name == "has":
            return str(args[1]) in str(args[0])
        if name in CLOCK:
            moment = now.astimezone(_zone(args[0])) if args else now
            # 和 NewAPI 一样，周日是 0
            if name == "weekday":
                return (moment.weekday() + 1) % 7
            return getattr(moment, name)
        numbers = [_number(x) for x in args]
        if name == "fixed":
            return numbers[0] * (SCALE if self.per_million else 1)
        if name in ("min", "max"):
            return (min if name == "min" else max)(numbers)
        if name == "abs":
            return abs(numbers[0])
        rounding = "ROUND_CEILING" if name == "ceil" else "ROUND_FLOOR"
        return numbers[0].to_integral_value(rounding=rounding)


@lru_cache(maxsize=64)
def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except Exception:
        raise PriceError(f"没有「{name}」这个时区，例如 Asia/Shanghai") from None


@lru_cache(maxsize=256)
def compile_price(source: str) -> Price:
    return Price(source)
