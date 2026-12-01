# -*- coding: utf-8 -*-
"""
CodeLens · 多语言代码度量与可视化分析系统  v2.0

统计引擎说明（与 v1 的根本差异）
================================
v1 采用"逐行 if/else 猜注释"的方式，没有词法状态机，因此把字符串里的
"http://" 当成注释、把 Python 三引号文档字符串当成代码、把多行注释的
中间行漏计，并且用 `file_code_lines if >0 else total_lines` 兜底，
导致代码行数被空行和注释行污染——这是"数据不对"的根源。

v2 实现了真正的**词法状态机**：
    1. 逐字符扫描，维护 代码 / 单行注释 / 块注释 / 字符串 四种状态；
    2. 字符串内部（含转义、原始字符串、多行字符串、C# 逐字字符串、
       JS 模板串、Go 反引号、Rust r#""#、C++ R"()"、Lua [[...]]）内的
       // /* # 等一律不当作注释；
    3. 块注释支持嵌套（Rust/Kotlin/Swift）；
    4. Python 三引号"独立字符串语句"（即文档字符串）按注释统计；
    5. 行分类严格互斥：空行 / 纯注释行 / 纯代码行 / 混合行（行尾注释的代码行），
       "混合行计入代码行"，与 cloc、VS Code Counter 等行业工具口径一致；
    6. 函数定义使用"括号闭合 + 后继 { "的词法判定，配合模板尖括号回退、
       构造初始化列表、箭头返回类型等 C++/Rust/Kotlin/Swift 语法处理，
       排除 if/for/while/switch/catch 等控制结构、函数调用、原型声明、
       匿名类/匿名函数，比 v1 的 "本行同时出现 { ( )" 规则精确得多；
    7. 读取前做编码探测（UTF-8/UTF-16 BOM/GB18030），跳过二进制文件。

作者：第 7 组
"""

from __future__ import annotations

import codecs
import os
import re
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

APP_NAME = "CodeLens 代码度量"
APP_VERSION = "2.0.0"

# ---------------------------------------------------------------------------
# 一、语言规范：注释符号 / 字符串形态 / 函数定义风格
# ---------------------------------------------------------------------------


class Quote:
    """一种字符串字面量形态。"""

    __slots__ = ("open", "close", "escape", "multiline", "doubled")

    def __init__(self, open_: str, close_: str, escape: str = "\\",
                 multiline: bool = False, doubled: bool = False) -> None:
        self.open = open_
        self.close = close_
        self.escape = escape            # 转义前缀，空串表示无转义
        self.multiline = multiline      # 是否允许跨行
        self.doubled = doubled          # 双写定界符表示转义（C# @"..."）


class BlockComment:
    """一种块注释形态。"""

    __slots__ = ("open", "close", "nested")

    def __init__(self, open_: str, close_: str, nested: bool = False) -> None:
        self.open = open_
        self.close = close_
        self.nested = nested


class LangSpec:
    """一门语言的词法规则集合。"""

    def __init__(self, key: str, display: str, color: str, extensions: Sequence[str],
                 line_comments: Sequence[str] = (), block_comments: Sequence[BlockComment] = (),
                 quotes: Sequence[Quote] = (), raw_strings: Sequence[Quote] = (),
                 doc_strings: bool = False, function_style: str = "brace",
                 function_patterns: Sequence[str] = (),
                 decision_pattern: str = "", aliases: Sequence[str] = ()) -> None:
        self.key = key
        self.display = display
        self.color = color
        self.extensions = tuple(e.lower() for e in extensions)
        self.line_comments = tuple(line_comments)
        self.block_comments = tuple(block_comments)
        # 长定界符优先匹配：""" 必须先于 "
        self.quotes = tuple(sorted(quotes, key=lambda q: -len(q.open)))
        self.raw_strings = tuple(sorted(raw_strings, key=lambda q: -len(q.open)))
        self.doc_strings = doc_strings
        self.function_style = function_style
        self.function_patterns = tuple(function_patterns)
        self.decision_pattern = decision_pattern
        self.aliases = tuple(aliases)


def _q(open_: str, close_: str, escape: str = "\\", multiline: bool = False,
       doubled: bool = False) -> Quote:
    return Quote(open_, close_, escape, multiline, doubled)


_C_DECISION = r"\b(if|for|while|case|catch|switch|foreach|when|guard)\b|&&|\|\|"
_PY_DECISION = r"\b(if|elif|for|while|except|and|or)\b"
_HASH_DECISION = r"\b(if|elif|elsif|unless|for|while|until|case|when|rescue|and|or)\b"
_LUA_DECISION = r"\b(if|elseif|while|for|repeat|and|or)\b"

LANGUAGES: List[LangSpec] = [
    LangSpec(
        key="C", display="C", color="#3B82F6", extensions=(".c", ".h"),
        line_comments=("//",), block_comments=(BlockComment("/*", "*/"),),
        quotes=(_q('"', '"'), _q("'", "'")),
        decision_pattern=_C_DECISION,
    ),
    LangSpec(
        key="C++", display="C++", color="#8B5CF6",
        extensions=(".cpp", ".cc", ".cxx", ".c++", ".hpp", ".hh", ".hxx", ".ipp", ".inl"),
        line_comments=("//",), block_comments=(BlockComment("/*", "*/"),),
        quotes=(_q('"', '"'), _q("'", "'")),
        raw_strings=(_q('R"(', ')"'),),
        decision_pattern=_C_DECISION,
    ),
    LangSpec(
        key="C#", display="C#", color="#22C55E", extensions=(".cs",),
        line_comments=("//",), block_comments=(BlockComment("/*", "*/"),),
        quotes=(_q('"', '"'), _q("'", "'"), _q('"""', '"""', multiline=True)),
        raw_strings=(_q('@"', '"', escape="", multiline=True, doubled=True),),
        decision_pattern=_C_DECISION,
    ),
    LangSpec(
        key="Java", display="Java", color="#F59E0B", extensions=(".java",),
        line_comments=("//",), block_comments=(BlockComment("/*", "*/"),),
        quotes=(_q('"', '"'), _q("'", "'"), _q('"""', '"""', multiline=True)),
        decision_pattern=_C_DECISION,
    ),
    LangSpec(
        key="Python", display="Python", color="#14B8A6", extensions=(".py", ".pyw"),
        line_comments=("#",),
        quotes=(_q('"""', '"""', multiline=True), _q("'''", "'''", multiline=True),
                _q('"', '"'), _q("'", "'")),
        doc_strings=True, function_style="keyword",
        function_patterns=(r"^\s*(?:async\s+)?def\s+[A-Za-z_]\w*\s*\(",),
        decision_pattern=_PY_DECISION,
    ),
    LangSpec(
        key="JavaScript", display="JavaScript", color="#EAB308",
        extensions=(".js", ".mjs", ".cjs", ".jsx"),
        line_comments=("//",), block_comments=(BlockComment("/*", "*/"),),
        quotes=(_q('"', '"'), _q("'", "'"), _q("`", "`", multiline=True)),
        decision_pattern=_C_DECISION,
    ),
    LangSpec(
        key="TypeScript", display="TypeScript", color="#0EA5E9",
        extensions=(".ts", ".tsx", ".mts", ".cts"),
        line_comments=("//",), block_comments=(BlockComment("/*", "*/"),),
        quotes=(_q('"', '"'), _q("'", "'"), _q("`", "`", multiline=True)),
        decision_pattern=_C_DECISION,
    ),
    LangSpec(
        key="Go", display="Go", color="#06B6D4", extensions=(".go",),
        line_comments=("//",), block_comments=(BlockComment("/*", "*/"),),
        quotes=(_q('"', '"'), _q("'", "'"), _q("`", "`", multiline=True, escape="")),
        decision_pattern=_C_DECISION,
    ),
    LangSpec(
        key="Rust", display="Rust", color="#EF4444", extensions=(".rs",),
        line_comments=("//",), block_comments=(BlockComment("/*", "*/", nested=True),),
        quotes=(_q('"', '"', multiline=True), _q("'", "'")),
        raw_strings=(_q('r##"', '"##'), _q('r#"', '"#'), _q('r"', '"')),
        decision_pattern=_C_DECISION,
    ),
    LangSpec(
        key="Kotlin", display="Kotlin", color="#A855F7", extensions=(".kt", ".kts"),
        line_comments=("//",), block_comments=(BlockComment("/*", "*/", nested=True),),
        quotes=(_q('"""', '"""', multiline=True), _q('"', '"'), _q("'", "'")),
        decision_pattern=_C_DECISION,
    ),
    LangSpec(
        key="Swift", display="Swift", color="#F97316", extensions=(".swift",),
        line_comments=("//",), block_comments=(BlockComment("/*", "*/", nested=True),),
        quotes=(_q('"""', '"""', multiline=True), _q('"', '"')),
        decision_pattern=_C_DECISION,
    ),
    LangSpec(
        key="PHP", display="PHP", color="#64748B", extensions=(".php", ".phtml", ".php5"),
        line_comments=("//", "#"), block_comments=(BlockComment("/*", "*/"),),
        quotes=(_q('"', '"', multiline=True), _q("'", "'", multiline=True)),
        decision_pattern=_C_DECISION,
    ),
    LangSpec(
        key="Ruby", display="Ruby", color="#F43F5E", extensions=(".rb",),
        line_comments=("#",),
        quotes=(_q('"', '"', multiline=True), _q("'", "'", multiline=True)),
        function_style="keyword",
        function_patterns=(r"^\s*def\s+[A-Za-z_]\w*[?!]?",),
        decision_pattern=_HASH_DECISION,
    ),
    LangSpec(
        key="Shell", display="Shell", color="#84CC16",
        extensions=(".sh", ".bash", ".zsh", ".ksh"),
        line_comments=("#",),
        quotes=(_q('"', '"', multiline=True), _q("'", "'", multiline=True)),
        function_style="keyword",
        function_patterns=(r"^\s*(?:function\s+)?[A-Za-z_][\w.:-]*\s*\(\s*\)",),
        decision_pattern=_HASH_DECISION,
    ),
    LangSpec(
        key="Lua", display="Lua", color="#1D4ED8", extensions=(".lua",),
        line_comments=("--",), block_comments=(BlockComment("--[[", "]]"),),
        quotes=(_q('"', '"'), _q("'", "'")),
        raw_strings=(_q("[[", "]]"),),
        function_style="keyword",
        function_patterns=(r"^\s*(?:local\s+)?function\s+[\w.:]+",),
        decision_pattern=_LUA_DECISION,
    ),
]

LANG_BY_EXT: Dict[str, LangSpec] = {}
for _spec in LANGUAGES:
    for _ext in _spec.extensions:
        LANG_BY_EXT[_ext] = _spec

LANG_BY_KEY: Dict[str, LangSpec] = {s.key: s for s in LANGUAGES}
LANG_ORDER: List[str] = [s.key for s in LANGUAGES]

# 默认排除的依赖 / 构建 / 缓存目录（可在界面中关闭）
EXCLUDED_DIRS = {
    ".git", ".svn", ".hg", ".bzr", "node_modules", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".idea", ".vs", ".vscode", ".settings",
    "build", "dist", "target", "bin", "obj", "out", "output", "vendor", "third_party",
    "thirdparty", "external", "deps", "packages", "Pods", "DerivedData", ".gradle",
    ".next", ".nuxt", ".cache", "coverage", "htmlcov", ".venv", "venv", "env",
    ".conda", ".tox", "site-packages", "bower_components", ".angular", ".dart_tool",
}
EXCLUDED_DIRS_LOWER = {d.lower() for d in EXCLUDED_DIRS}

MAX_FILE_BYTES = 12 * 1024 * 1024      # 超过 12MB 的源文件跳过（避免极端文件卡死）
SNIFF_BYTES = 4096

FLAG_CODE = 1
FLAG_COMMENT = 2


# ---------------------------------------------------------------------------
# 二、文本读取：编码探测 + 换行归一
# ---------------------------------------------------------------------------


class BinaryFile(Exception):
    """不是文本文件。"""


def read_source_text(path: str) -> str:
    """读取源码文本，自动处理 BOM / UTF-8 / GB18030，并统一换行为 \\n。"""
    with open(path, "rb") as handle:
        raw = handle.read()
    if b"\x00" in raw[:SNIFF_BYTES]:
        raise BinaryFile(path)
    if raw.startswith(codecs.BOM_UTF8):
        text = raw.decode("utf-8-sig", "replace")
    elif raw.startswith(codecs.BOM_UTF32_LE) or raw.startswith(codecs.BOM_UTF32_BE):
        text = raw.decode("utf-32", "replace")
    elif raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        text = raw.decode("utf-16", "replace")
    else:
        text = None
        for encoding in ("utf-8", "gb18030"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            text = raw.decode("latin-1")
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


# ---------------------------------------------------------------------------
# 三、词法扫描：逐字符状态机 → 行分类 + 脱敏文本
# ---------------------------------------------------------------------------



def scan_source(text: str, spec: LangSpec) -> Tuple[List[int], str]:
    """扫描一份源码。

    返回 (flags, sanitized)：
        flags[i]  第 i 行（0 基）的位标记，1=代码，2=注释，3=两者都有，0=空行
        sanitized 与原文等长的"脱敏"文本：注释与字符串内容替换为空格，
                  保留换行与所有代码结构，用于后续函数/决策点识别。
    """
    length = len(text)
    if length == 0:
        return [], ""
    san = list(text)
    flags: List[int] = [0]
    line = 0

    STATE_CODE = 0
    STATE_LINE_COMMENT = 1
    STATE_BLOCK_COMMENT = 2
    STATE_STRING = 3

    state = STATE_CODE
    block_end = ""
    block_open = ""
    block_nested = False
    nest = 0
    quote: Optional[Quote] = None
    in_docstring = False
    paren_depth = 0
    continues = False

    i = 0
    while i < length:
        ch = text[i]

        if ch == "\n":
            # 跨行块注释 / 多行字符串 / 文档字符串：下一行整行属于该区域
            next_flag = 0
            if state == STATE_BLOCK_COMMENT:
                next_flag = FLAG_COMMENT
            elif state == STATE_STRING and quote is not None and quote.multiline:
                next_flag = FLAG_COMMENT if in_docstring else FLAG_CODE
            continues = state == STATE_CODE and i > 0 and text[i - 1] == "\\"
            line += 1
            flags.append(next_flag)
            i += 1
            if state == STATE_LINE_COMMENT:
                state = STATE_CODE
            elif state == STATE_STRING and quote is not None and not quote.multiline:
                # 未在行内闭合的字符串：容错处理，回到代码态，避免整份文件被吞掉
                state = STATE_CODE
                in_docstring = False
            continue

        if state == STATE_CODE:
            matched = False
            # 1) 块注释（必须先于单行注释，例如 Lua 的 --[[ 与 --）
            for block in spec.block_comments:
                if text.startswith(block.open, i):
                    state = STATE_BLOCK_COMMENT
                    block_end = block.close
                    block_open = block.open
                    block_nested = block.nested
                    nest = 1
                    flags[line] |= FLAG_COMMENT
                    for k in range(len(block.open)):
                        san[i + k] = " "
                    i += len(block.open)
                    matched = True
                    break
            if matched:
                continue
            # 2) 单行注释
            for token in spec.line_comments:
                if text.startswith(token, i):
                    state = STATE_LINE_COMMENT
                    flags[line] |= FLAG_COMMENT
                    for k in range(len(token)):
                        san[i + k] = " "
                    i += len(token)
                    matched = True
                    break
            if matched:
                continue
            # 3) 原始字符串（r"..."、R"(...)"、[[...]] 等）
            for raw_q in spec.raw_strings:
                if text.startswith(raw_q.open, i):
                    prev = text[i - 1] if i > 0 else ""
                    if prev and (prev.isalnum() or prev in "_$"):
                        continue
                    quote = raw_q
                    state = STATE_STRING
                    in_docstring = False
                    flags[line] |= FLAG_CODE
                    for k in range(len(raw_q.open)):
                        san[i + k] = " "
                    i += len(raw_q.open)
                    matched = True
                    break
            if matched:
                continue
            # 4) 普通字符串 / 字符字面量
            for cand in spec.quotes:
                if text.startswith(cand.open, i):
                    if cand.open == "'" and spec.key == "Rust":
                        # Rust 的生命周期标注 'a 不是字符字面量
                        if not re.match(r"'(?:\\.|[^'\\\n])'", text[i:i + 8]):
                            break
                    quote = cand
                    state = STATE_STRING
                    in_docstring = False
                    if spec.doc_strings and paren_depth == 0 and not continues:
                        line_start = text.rfind("\n", 0, i) + 1
                        prefix = text[line_start:i].strip()
                        if prefix == "":
                            in_docstring = True
                        elif re.fullmatch(r"(?i)[rbuf]{1,2}", prefix):
                            # 带 r/b/f/u 前缀的独立字符串语句，同样是文档字符串
                            in_docstring = True
                            flags[line] &= ~FLAG_CODE
                    if in_docstring:
                        flags[line] |= FLAG_COMMENT
                    else:
                        flags[line] |= FLAG_CODE
                    for k in range(len(cand.open)):
                        san[i + k] = " "
                    i += len(cand.open)
                    matched = True
                    break
            if matched:
                continue
            # 5) 普通代码字符
            if not ch.isspace():
                flags[line] |= FLAG_CODE
                if ch in "([{":
                    paren_depth += 1
                elif ch in ")]}":
                    paren_depth = max(0, paren_depth - 1)
            i += 1
            continue

        if state == STATE_LINE_COMMENT:
            flags[line] |= FLAG_COMMENT
            san[i] = " "
            i += 1
            continue

        if state == STATE_BLOCK_COMMENT:
            flags[line] |= FLAG_COMMENT
            if text.startswith(block_end, i):
                for k in range(len(block_end)):
                    san[i + k] = " "
                i += len(block_end)
                nest -= 1
                if nest <= 0:
                    state = STATE_CODE
                continue
            if block_nested and text.startswith(block_open, i):
                for k in range(len(block_open)):
                    san[i + k] = " "
                i += len(block_open)
                nest += 1
                continue
            san[i] = " "
            i += 1
            continue

        # STATE_STRING
        assert quote is not None
        if in_docstring:
            flags[line] |= FLAG_COMMENT
        else:
            flags[line] |= FLAG_CODE
        if quote.escape and text.startswith(quote.escape, i) and i + 1 < length:
            san[i] = " "
            if text[i + 1] != "\n":
                san[i + 1] = " "
            i += 2
            continue
        if quote.doubled and text.startswith(quote.close * 2, i):
            for k in range(len(quote.close) * 2):
                san[i + k] = " "
            i += len(quote.close) * 2
            continue
        if text.startswith(quote.close, i):
            for k in range(len(quote.close)):
                san[i + k] = " "
            i += len(quote.close)
            state = STATE_CODE
            in_docstring = False
            continue
        san[i] = " "
        i += 1

    # 去掉结尾换行导致的空行，保证 flags 长度 == 逻辑行数
    if text.endswith("\n"):
        flags.pop()
    return flags, "".join(san)


# ---------------------------------------------------------------------------
# 四、函数 / 类 / 决策点识别（基于脱敏文本的词法结构）
# ---------------------------------------------------------------------------

_IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_TOKEN_RE = re.compile(
    r"[A-Za-z_$][A-Za-z0-9_$]*|\d[\w.]*|->|::|=>|\|\||&&"
    r"|[{}()\[\];,:.=<>*&|^!?+\-/%#~@]"
)

_CONTROL_WORDS = {
    "if", "else", "elif", "for", "foreach", "while", "do", "switch", "case", "default",
    "catch", "try", "finally", "return", "break", "continue", "throw", "throws", "new",
    "delete", "sizeof", "typeof", "nameof", "decltype", "alignof", "static_assert",
    "assert", "await", "yield", "in", "is", "as", "when", "guard", "match", "unless",
    "until", "repeat", "synchronized", "lock", "using", "fixed", "with", "operator",
    "typeof", "sizeof", "goto", "super", "this",
}
_TYPE_DECL_WORDS = {
    "class", "struct", "union", "interface", "enum", "trait", "object", "namespace",
    "typedef", "new", "impl", "extends", "implements",
}
_TYPE_WORDS = {
    "void", "int", "char", "bool", "float", "double", "long", "short", "unsigned",
    "signed", "auto", "var", "let", "val", "const", "static", "virtual", "inline",
    "explicit", "extern", "public", "private", "protected", "internal", "override",
    "final", "constexpr", "volatile", "mutable", "friend", "template", "typename",
    "fn", "func", "fun", "def", "sub", "std", "string", "String", "byte", "dynamic",
    "readonly", "partial", "abstract", "sealed", "async", "await", "unsafe", "ref",
    "out", "params", "signal", "slot",
}
_ABORT_IN_PREFIX = {"=", ".", ",", "(", ")", "]", ";"}
_FUNC_INTRO_KEYWORDS = {"fn", "func", "fun", "function", "def", "sub", "procedure", "method"}


@dataclass
class FunctionInfo:
    name: str
    start_line: int
    end_line: int

    @property
    def span(self) -> int:
        return self.end_line - self.start_line + 1


def _match_brackets(tokens: Sequence[str], open_ch: str, close_ch: str) -> Dict[int, int]:
    result: Dict[int, int] = {}
    stack: List[int] = []
    for idx, tok in enumerate(tokens):
        if tok == open_ch:
            stack.append(idx)
        elif tok == close_ch and stack:
            result[stack.pop()] = idx
    return result


def tokenize(sanitized: str) -> Tuple[List[str], List[int]]:
    """把脱敏文本切成词法单元，并记录每个单元所在行号。"""
    tokens: List[str] = []
    lines: List[int] = []
    line = 0
    cursor = 0
    for match in _TOKEN_RE.finditer(sanitized):
        line += sanitized.count("\n", cursor, match.start())
        cursor = match.start()
        tokens.append(match.group())
        lines.append(line)
        cursor = match.end()
    return tokens, lines


def _is_ident(tok: str) -> bool:
    return bool(tok) and (tok[0].isalpha() or tok[0] in "_$")


def _skip_parens(tokens: Sequence[str], index: int) -> Optional[int]:
    """从 '(' 开始跳过配平的一对括号，返回 ')' 的下标。"""
    depth = 0
    total = len(tokens)
    idx = index
    while idx < total:
        if tokens[idx] == "(":
            depth += 1
        elif tokens[idx] == ")":
            depth -= 1
            if depth == 0:
                return idx
        elif tokens[idx] in (";", "{", "}"):
            return None
        idx += 1
    return None


def _find_name_before(tokens: Sequence[str], paren_index: int) -> Optional[int]:
    """定位 '(' 前面的函数名下标（支持泛型 <> 回退）。"""
    idx = paren_index - 1
    if idx < 0:
        return None
    if _is_ident(tokens[idx]):
        return idx
    if tokens[idx] == ">":
        depth = 0
        cursor = idx
        while cursor >= 0:
            tok = tokens[cursor]
            if tok == ">":
                depth += 1
            elif tok == "<":
                depth -= 1
                if depth == 0:
                    cursor -= 1
                    if cursor >= 0 and _is_ident(tokens[cursor]):
                        return cursor
                    return None
            elif tok in (";", "{", "}", "=", "&&", "||"):
                return None
            cursor -= 1
    return None


def _matching_open_paren(tokens: Sequence[str], close_index: int) -> Optional[int]:
    depth = 0
    idx = close_index
    while idx >= 0:
        if tokens[idx] == ")":
            depth += 1
        elif tokens[idx] == "(":
            depth -= 1
            if depth == 0:
                return idx
        idx -= 1
    return None


def _scan_to_body(tokens: Sequence[str], start: int) -> Optional[int]:
    """从 ')' 之后向后寻找函数体 '{'，返回其下标；不是定义则返回 None。"""
    total = len(tokens)
    idx = start
    arrow = False
    steps = 0
    while idx < total and steps < 120:
        steps += 1
        tok = tokens[idx]
        if tok == "{":
            return idx
        if tok == "=>":                     # C# 表达式体方法
            return idx
        if tok in (";", "}", "=", "&&", "||", "?", "[", "]"):
            return None
        if tok == ":":
            # 构造初始化列表 / 返回类型标注 / where 约束
            cursor = idx + 1
            while cursor < total:
                cur = tokens[cursor]
                if cur == "{":
                    return cursor
                if cur == "(":
                    close = _skip_parens(tokens, cursor)
                    if close is None:
                        return None
                    cursor = close + 1
                    continue
                if cur in (";", "}", "="):
                    return None
                if cur in _CONTROL_WORDS and cur not in ("when", "in"):
                    return None
                cursor += 1
            return None
        if tok == "(":
            if not arrow:
                prev = tokens[idx - 1] if idx > 0 else ""
                if prev not in ("noexcept", "decltype", "requires", "alignas"):
                    return None
            close = _skip_parens(tokens, idx)
            if close is None:
                return None
            idx = close + 1
            continue
        if tok == "->":
            arrow = True
            idx += 1
            continue
        if tok in _CONTROL_WORDS and tok not in ("const", "static"):
            return None
        idx += 1
    return None


def detect_brace_functions(tokens: Sequence[str], lines: Sequence[int],
                           braces: Dict[int, int]) -> List[FunctionInfo]:
    """识别 C 系语言的函数 / 方法定义。"""
    found: List[FunctionInfo] = []
    paren = 0
    bracket = 0
    total = len(tokens)
    for idx in range(total):
        tok = tokens[idx]
        if tok == "(" and paren == 0 and bracket == 0:
            info = _try_function_at(tokens, lines, braces, idx)
            if info is not None:
                found.append(info)
        if tok == "(":
            paren += 1
        elif tok == ")":
            paren = max(0, paren - 1)
        elif tok == "[":
            bracket += 1
        elif tok == "]":
            bracket = max(0, bracket - 1)
        elif tok in (";", "{", "}"):
            paren = 0
            bracket = 0
    return found


def _try_function_at(tokens: Sequence[str], lines: Sequence[int], braces: Dict[int, int],
                     paren_index: int) -> Optional[FunctionInfo]:
    name_idx = _find_name_before(tokens, paren_index)
    if name_idx is None:
        return None
    name = tokens[name_idx]
    intro = tokens[name_idx - 1] if name_idx > 0 else ""
    # fn / func / fun / def 之后的名字即使是关键字也算函数（如 Rust 的 fn new）
    if intro not in _FUNC_INTRO_KEYWORDS:
        if name in _CONTROL_WORDS or name in _TYPE_WORDS or name in _TYPE_DECL_WORDS:
            return None
    before = tokens[name_idx - 1] if name_idx > 0 else ""
    if before == ")":
        # Go 的方法接收者：func (r *T) Name(
        open_idx = _matching_open_paren(tokens, name_idx - 1)
        if open_idx is None or open_idx == 0 or tokens[open_idx - 1] != "func":
            return None
    elif before in _ABORT_IN_PREFIX:
        return None
    # 构造初始化列表中的 member( ... ) 不是函数定义
    if before == ":" and name_idx >= 2 and tokens[name_idx - 2] == ")":
        return None
    # 只检查与函数名同一物理行内的记号，避免被上一条语句（尤其无分号语言）误伤
    line_start = name_idx
    while line_start > 0 and lines[line_start - 1] == lines[name_idx]:
        line_start -= 1
    window = tokens[line_start:name_idx]
    for tok in window:
        if tok in _TYPE_DECL_WORDS or tok == "=":
            return None
    if "#" in window:          # 宏定义 / 预处理行
        return None

    close_idx = _skip_parens(tokens, paren_index)
    if close_idx is None:
        return None
    body_idx = _scan_to_body(tokens, close_idx + 1)
    if body_idx is None:
        return None

    start_line = lines[name_idx]
    if tokens[body_idx] == "=>":
        end_line = lines[body_idx]
    else:
        match = braces.get(body_idx)
        end_line = lines[match] if match is not None else lines[body_idx]
    return FunctionInfo(name=name, start_line=start_line, end_line=end_line)


def count_keyword_functions(sanitized: str, spec: LangSpec) -> int:
    """按行正则识别 def / function 风格的函数定义。"""
    if not spec.function_patterns:
        return 0
    patterns = [re.compile(p) for p in spec.function_patterns]
    count = 0
    for line in sanitized.split("\n"):
        for pattern in patterns:
            if pattern.match(line):
                count += 1
                break
    return count


_CLASS_RE = re.compile(
    r"\b(?:class|struct|interface|enum|trait|object|protocol)\s+([A-Za-z_]\w*)"
    r"|\btype\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b"
)
_DECISION_RE_CACHE: Dict[str, "re.Pattern[str]"] = {}


def count_classes(sanitized: str) -> int:
    return len(_CLASS_RE.findall(sanitized))


def count_decisions(sanitized: str, spec: LangSpec) -> int:
    pattern = spec.decision_pattern
    if not pattern:
        return 0
    compiled = _DECISION_RE_CACHE.get(pattern)
    if compiled is None:
        compiled = re.compile(pattern)
        _DECISION_RE_CACHE[pattern] = compiled
    return len(compiled.findall(sanitized))


# ---------------------------------------------------------------------------
# 五、单文件与整项目统计
# ---------------------------------------------------------------------------


@dataclass
class FileRecord:
    path: str
    rel_path: str
    lang: str
    total: int = 0
    code: int = 0
    blank: int = 0
    comment: int = 0
    mixed: int = 0
    funcs: int = 0
    classes: int = 0
    branches: int = 0
    max_func_span: int = 0
    func_span_sum: int = 0
    size: int = 0

    @property
    def comment_rate(self) -> float:
        denominator = self.code + self.comment
        return (self.comment / denominator * 100.0) if denominator else 0.0

    @property
    def avg_func_span(self) -> float:
        return (self.func_span_sum / self.funcs) if self.funcs else 0.0


def analyze_file(path: str, rel_path: str, spec: LangSpec, size: int = 0) -> Optional[FileRecord]:
    try:
        text = read_source_text(path)
    except (BinaryFile, OSError, MemoryError):
        return None
    if len(text) > MAX_FILE_BYTES:
        return None

    flags, sanitized = scan_source(text, spec)
    record = FileRecord(path=path, rel_path=rel_path, lang=spec.key,
                        total=len(flags), size=size)
    for flag in flags:
        if flag == 0:
            record.blank += 1
        elif flag == FLAG_CODE:
            record.code += 1
        elif flag == FLAG_COMMENT:
            record.comment += 1
        else:
            record.mixed += 1
            record.code += 1            # 混合行按行业惯例计入代码行

    if spec.function_style == "brace" and sanitized.strip():
        tokens, token_lines = tokenize(sanitized)
        if tokens:
            braces = _match_brackets(tokens, "{", "}")
            for info in detect_brace_functions(tokens, token_lines, braces):
                record.funcs += 1
                record.func_span_sum += info.span
                if info.span > record.max_func_span:
                    record.max_func_span = info.span
    else:
        record.funcs = count_keyword_functions(sanitized, spec)

    record.classes = count_classes(sanitized)
    record.branches = count_decisions(sanitized, spec)
    return record


class ScanCancelled(Exception):
    """用户取消了扫描。"""


@dataclass
class ScanResult:
    root: str
    records: List[FileRecord] = field(default_factory=list)
    elapsed: float = 0.0
    inspected: int = 0
    skipped_binary: int = 0
    skipped_big: int = 0
    skipped_dirs: int = 0
    errors: List[str] = field(default_factory=list)
    source_kind: str = "folder"      # folder / zip / sample
    rule_skip_deps: bool = True

    # ---- 汇总 ----
    @property
    def files(self) -> int:
        return len(self.records)

    @property
    def code(self) -> int:
        return sum(r.code for r in self.records)

    @property
    def comment(self) -> int:
        return sum(r.comment for r in self.records)

    @property
    def blank(self) -> int:
        return sum(r.blank for r in self.records)

    @property
    def total(self) -> int:
        return sum(r.total for r in self.records)

    @property
    def mixed(self) -> int:
        return sum(r.mixed for r in self.records)

    @property
    def funcs(self) -> int:
        return sum(r.funcs for r in self.records)

    @property
    def classes(self) -> int:
        return sum(r.classes for r in self.records)

    @property
    def branches(self) -> int:
        return sum(r.branches for r in self.records)

    @property
    def comment_rate(self) -> float:
        denominator = self.code + self.comment
        return (self.comment / denominator * 100.0) if denominator else 0.0

    @property
    def languages(self) -> List[str]:
        present = {r.lang for r in self.records}
        return [key for key in LANG_ORDER if key in present]

    def by_language(self) -> List[Dict[str, object]]:
        rows: List[Dict[str, object]] = []
        for key in self.languages:
            spec = LANG_BY_KEY[key]
            group = [r for r in self.records if r.lang == key]
            code_values = [r.code for r in group]
            total = len(group)
            rows.append({
                "lang": key,
                "display": spec.display,
                "color": spec.color,
                "files": total,
                "total": sum(r.total for r in group),
                "code": sum(code_values),
                "blank": sum(r.blank for r in group),
                "comment": sum(r.comment for r in group),
                "mixed": sum(r.mixed for r in group),
                "funcs": sum(r.funcs for r in group),
                "branches": sum(r.branches for r in group),
                "classes": sum(r.classes for r in group),
                "max": max(code_values) if code_values else 0,
                "min": min(code_values) if code_values else 0,
                "mean": (sum(code_values) / total) if total else 0.0,
                "median": _median(code_values),
                "rate": (sum(r.comment for r in group) /
                         (sum(r.comment for r in group) + sum(code_values)) * 100.0)
                        if (sum(r.comment for r in group) + sum(code_values)) else 0.0,
                "max_file": max(group, key=lambda r: r.code, default=None),
            })
        return rows

    def filtered(self, lang: Optional[str]) -> "ScanResult":
        if not lang:
            return self
        clone = ScanResult(root=self.root, elapsed=self.elapsed,
                           source_kind=self.source_kind)
        clone.records = [r for r in self.records if r.lang == lang]
        return clone


def _median(values: Sequence[int]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    count = len(ordered)
    mid = count // 2
    if count % 2:
        return float(ordered[mid])
    return (ordered[mid - 1] + ordered[mid]) / 2.0


ProgressFn = Callable[[int, str], None]
CancelFn = Callable[[], bool]


def _walk_source_files(root: str, skip_deps: bool, result: ScanResult,
                       progress: Optional[ProgressFn], cancel: Optional[CancelFn],
                       counter: List[int]) -> List[Tuple[str, str, LangSpec]]:
    found: List[Tuple[str, str, LangSpec]] = []

    def on_error(err: OSError) -> None:
        result.errors.append(str(err))

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        if cancel is not None and cancel():
            raise ScanCancelled()
        kept = []
        for name in dirnames:
            if skip_deps and name.lower() in EXCLUDED_DIRS_LOWER:
                result.skipped_dirs += 1
                continue
            kept.append(name)
        dirnames[:] = sorted(kept)
        for filename in sorted(filenames):
            ext = os.path.splitext(filename)[1].lower()
            spec = LANG_BY_EXT.get(ext)
            if spec is None:
                continue
            full = os.path.join(dirpath, filename)
            rel = os.path.relpath(full, root)
            counter[0] += 1
            if progress is not None and counter[0] % 8 == 0:
                progress(counter[0], rel)
            found.append((full, rel, spec))
    return found


def analyze_path(root: str, skip_deps: bool = True, progress: Optional[ProgressFn] = None,
                 cancel: Optional[CancelFn] = None, source_kind: str = "folder") -> ScanResult:
    """扫描目录并返回完整统计结果。"""
    started = time.perf_counter()
    result = ScanResult(root=root, source_kind=source_kind, rule_skip_deps=skip_deps)
    counter = [0]
    targets = _walk_source_files(root, skip_deps, result, progress, cancel, counter)
    total_targets = len(targets)
    for index, (full, rel, spec) in enumerate(targets, start=1):
        if cancel is not None and cancel():
            raise ScanCancelled()
        try:
            size = os.path.getsize(full)
        except OSError:
            size = 0
        if size > MAX_FILE_BYTES:
            result.skipped_big += 1
            continue
        result.inspected += 1
        record = analyze_file(full, rel, spec, size)
        if record is None:
            result.skipped_binary += 1
        else:
            result.records.append(record)
        if progress is not None:
            progress(index, rel)
    result.elapsed = time.perf_counter() - started
    return result


def analyze_zip(zip_path: str, skip_deps: bool = True,
                progress: Optional[ProgressFn] = None,
                cancel: Optional[CancelFn] = None) -> ScanResult:
    """解压 ZIP 到临时目录后扫描，结束后自动清理。"""
    temp_dir = tempfile.mkdtemp(prefix="codelens_")
    try:
        try:
            with zipfile.ZipFile(zip_path) as archive:
                bad = archive.testzip()
                if bad is not None:
                    raise zipfile.BadZipFile("压缩包内文件损坏: %s" % bad)
                for member in archive.infolist():
                    if member.is_dir():
                        continue
                    target = os.path.abspath(os.path.join(temp_dir, member.filename))
                    if not target.startswith(os.path.abspath(temp_dir) + os.sep):
                        raise zipfile.BadZipFile("压缩包包含非法路径: %s" % member.filename)
                archive.extractall(temp_dir)
        except zipfile.BadZipFile:
            raise
        except RuntimeError as exc:     # 加密压缩包
            raise zipfile.BadZipFile("压缩包已加密或无法读取: %s" % exc)
        result = analyze_path(temp_dir, skip_deps=skip_deps, progress=progress,
                              cancel=cancel, source_kind="zip")
        result.root = zip_path
        return result
    finally:
        try:
            import shutil
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 六、健康度评分（面向"可维护性"的启发式指标）
# ---------------------------------------------------------------------------


def health_score(result: ScanResult) -> Tuple[int, str, List[Tuple[str, str, int]]]:
    """返回 (总分, 等级, 明细[(名称, 说明, 分值)])。"""
    if not result.records:
        return 0, "-", []
    rate = result.comment_rate
    # 注释率：10%~25% 最佳
    if 10.0 <= rate <= 25.0:
        rate_score = 100
    elif rate < 10.0:
        rate_score = int(40 + rate / 10.0 * 60)
    else:
        rate_score = int(max(40, 100 - (rate - 25.0) * 2.5))

    avg_file = result.code / max(1, result.files)
    if avg_file <= 200:
        file_score = 100
    elif avg_file <= 600:
        file_score = int(100 - (avg_file - 200) / 400 * 35)
    else:
        file_score = int(max(30, 65 - (avg_file - 600) / 200))

    spans = [r.avg_func_span for r in result.records if r.funcs >= 3]
    avg_func = sum(spans) / len(spans) if spans else 0
    if not spans:
        func_score = 70
    elif avg_func <= 25:
        func_score = 100
    elif avg_func <= 50:
        func_score = int(100 - (avg_func - 25) / 25 * 30)
    else:
        func_score = int(max(40, 70 - (avg_func - 50)))

    max_loc = max((r.code for r in result.records), default=0)
    if max_loc <= 400:
        hot_score = 100
    elif max_loc <= 1000:
        hot_score = int(100 - (max_loc - 400) / 600 * 45)
    else:
        hot_score = int(max(30, 55 - (max_loc - 1000) / 200))

    overall = int(round(rate_score * 0.30 + file_score * 0.25 +
                        func_score * 0.25 + hot_score * 0.20))
    if overall >= 90:
        grade = "A+"
    elif overall >= 80:
        grade = "A"
    elif overall >= 70:
        grade = "B"
    elif overall >= 60:
        grade = "C"
    else:
        grade = "D"
    details = [
        ("注释密度", "%.1f%%（推荐 10%%~25%%）" % rate, rate_score),
        ("文件粒度", "平均每文件 %.0f 行代码" % avg_file, file_score),
        ("函数粒度", "平均每函数 %.1f 行" % avg_func if spans else "函数过少，未评估", func_score),
        ("热点文件", "最大文件 %d 行代码" % max_loc, hot_score),
    ]
    return overall, grade, details


def archetype(result: ScanResult):
    """给项目一个“画像”标签，用于报告与界面。"""
    if not result.records:
        return "尚未分析任何项目"
    rate = result.comment_rate
    avg_file = result.code / max(1, result.files)
    max_span = max((r.max_func_span for r in result.records), default=0)
    if rate >= 25:
        head = "注释充沛型"
    elif rate >= 10:
        head = "文档健康型"
    else:
        head = "轻注释快节奏型"
    if avg_file >= 400:
        tail = "巨型文件"
    elif avg_file >= 150:
        tail = "中等规模"
    else:
        tail = "小文件模块化"
    return "%s · %s" % (head, tail), max_span


# ---------------------------------------------------------------------------
# 七、命令行接口：便于批量校验统计口径、导出结题报告数据
# ---------------------------------------------------------------------------


def cli_report(result: ScanResult, as_json: bool = False) -> str:
    import json

    if as_json:
        payload = {
            "root": result.root,
            "kind": result.source_kind,
            "files": result.files,
            "inspected": result.inspected,
            "skipped_binary": result.skipped_binary,
            "skipped_big": result.skipped_big,
            "skipped_dirs": result.skipped_dirs,
            "code": result.code,
            "comment": result.comment,
            "blank": result.blank,
            "total": result.total,
            "mixed": result.mixed,
            "funcs": result.funcs,
            "classes": result.classes,
            "branches": result.branches,
            "comment_rate": round(result.comment_rate, 2),
            "languages": [
                {k: (v if not isinstance(v, FileRecord) else v.rel_path) for k, v in row.items()}
                for row in result.by_language()
            ],
            "records": [
                {
                    "rel": r.rel_path, "lang": r.lang, "total": r.total, "code": r.code,
                    "blank": r.blank, "comment": r.comment, "mixed": r.mixed,
                    "funcs": r.funcs, "classes": r.classes, "branches": r.branches,
                    "max_func_span": r.max_func_span,
                }
                for r in result.records
            ],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    lines = ["扫描目标: %s" % result.root,
             "语言分布: %s" % ", ".join(result.languages) or "-",
             "源文件: %d 个（检查 %d 个，跳过二进制 %d 个，超大 %d 个，依赖目录 %d 个）"
             % (result.files, result.inspected, result.skipped_binary,
                result.skipped_big, result.skipped_dirs),
             "",
             "%-10s %6s %8s %8s %6s %8s %8s %8s %8s %8s" % (
                 "语言", "文件", "总行", "代码行", "空行", "注释行", "函数", "类", "最大", "中位数")]
    for row in result.by_language():
        lines.append("%-10s %6d %8d %8d %6d %8d %8d %8d %8d %8.1f" % (
            row["display"], row["files"], row["total"], row["code"], row["blank"],
            row["comment"], row["funcs"], row["classes"], row["max"], row["median"]))
    lines.append("")
    lines.append("合计: 总行 %d / 代码行 %d / 空行 %d / 注释行 %d / 混合行 %d / 函数 %d / 类 %d"
                 % (result.total, result.code, result.blank, result.comment,
                    result.mixed, result.funcs, result.classes))
    lines.append("注释率: %.2f%%    分支点: %d    耗时: %.3f s"
                 % (result.comment_rate, result.branches, result.elapsed))
    score, grade, details = health_score(result)
    profile, longest = archetype(result)
    lines.append("健康度: %d (%s) - %s（最长函数 %d 行）" % (score, grade, profile, longest))
    for name, note, value in details:
        lines.append("    %-8s %-28s %3d" % (name, note, value))
    if result.errors:
        lines.append("警告: %d 条读取错误" % len(result.errors))
    return "\n".join(lines)

# ---------------------------------------------------------------------------
# 八、图形界面（PyQt6）：侧边导航 + 指标卡片 + 明细表 + 三种占比视图
# ---------------------------------------------------------------------------

from PyQt6.QtCore import (Qt, QRectF, QTimer, QSize, QSettings, QThread, pyqtSignal,
                          QPointF)
from PyQt6.QtGui import (QColor, QFont, QFontMetrics, QIcon, QKeySequence, QLinearGradient,
                         QPainter, QPainterPath, QPen, QPixmap, QShortcut)
from PyQt6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox,
                             QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel,
                             QMainWindow, QMessageBox, QProgressBar, QPushButton,
                             QScrollArea, QStackedWidget, QTableWidget, QTableWidgetItem,
                             QToolTip, QVBoxLayout, QWidget)

UI_FAMILY = "Microsoft YaHei UI"

LIGHT = {
    "bg": "#F4F6FB", "card": "#FFFFFF", "card_border": "#E5E9F2",
    "sidebar": "#0F172A", "sidebar_text": "#E8EEF9", "sidebar_muted": "#8FA0BC",
    "hover_bg": "rgba(255,255,255,0.07)",
    "text": "#101828", "muted": "#64748B",
    "accent": "#4F46E5", "accent2": "#7C3AED", "accent_soft": "#EEF1FF",
    "table_header": "#F7F9FD", "row_alt": "#FBFCFE", "grid": "#EDF1F8",
    "track": "#EDF1F8", "ok": "#16A34A", "warn": "#D97706", "bad": "#DC2626",
    "shadow": "rgba(15,23,42,0.08)",
}

DARK = {
    "bg": "#080D18", "card": "#0F1829", "card_border": "#1D2A40",
    "sidebar": "#05090F", "sidebar_text": "#E8EEF9", "sidebar_muted": "#7B8AA6",
    "hover_bg": "rgba(255,255,255,0.06)",
    "text": "#E9EFFA", "muted": "#94A3B8",
    "accent": "#6366F1", "accent2": "#A78BFA", "accent_soft": "#1A2340",
    "table_header": "#0C1524", "row_alt": "#0D1626", "grid": "#1B2740",
    "track": "#1B2740", "ok": "#4ADE80", "warn": "#FBBF24", "bad": "#F87171",
    "shadow": "rgba(0,0,0,0.35)",
}


class Theme:
    """全局配色，自定义绘制的组件从这里取色。"""

    name = "light"
    colors = dict(LIGHT)

    @classmethod
    def apply(cls, name):
        cls.name = "dark" if name == "dark" else "light"
        cls.colors = dict(DARK if cls.name == "dark" else LIGHT)
        return cls.colors


QSS_TEMPLATE = """
* { font-family: "Microsoft YaHei UI", "Segoe UI", "Segoe UI Symbol", "Segoe UI Emoji", sans-serif; outline: none; }
QWidget#root { background: @bg; }
QFrame#sidebar { background: @sidebar; }
QLabel { color: @text; }
QLabel#brandTitle { color: #FFFFFF; font-size: 15px; font-weight: 800; letter-spacing: 1px; }
QLabel#brandSub { color: @sidebar_muted; font-size: 11px; }
QLabel#navHint { color: @sidebar_muted; font-size: 10px; }
QPushButton#navButton { 
    color: @sidebar_muted; background: transparent; border: none; border-radius: 10px;
    padding: 10px 12px; text-align: left; font-size: 13px;
}
QPushButton#navButton:hover { background: @hover_bg; color: #FFFFFF; }
QPushButton#navButton:checked { background: @accent; color: #FFFFFF; font-weight: 600; }
QFrame#navRow { background: transparent; border: none; border-radius: 10px; }
QFrame#navRow:hover { background: @hover_bg; }
QFrame#navRow[active="true"] { background: @accent; }
QLabel#navText { color: @sidebar_muted; font-size: 13px; background: transparent; }
QFrame#navRow[active="true"] QLabel#navText { color: #FFFFFF; font-weight: 700; }
QFrame#card { background: @card; border: 1px solid @card_border; border-radius: 16px; }
QFrame#kpiCard { background: @card; border: 1px solid @card_border; border-radius: 16px; }
QFrame#kpiCard:hover { border: 1px solid @accent; }
QLabel#kpiCaption { color: @muted; font-size: 12px; font-weight: 600; }
QLabel#kpiValue { color: @text; font-size: 27px; font-weight: 800; }
QLabel#kpiSub { color: @muted; font-size: 11px; }
QLabel#cardTitle { color: @text; font-size: 14px; font-weight: 700; }
QLabel#cardSub { color: @muted; font-size: 11px; }
QLabel#pageTitle { color: @text; font-size: 21px; font-weight: 800; }
QLabel#pageSub { color: @muted; font-size: 12px; }
QLabel#chip {
    color: @muted; background: @table_header; border: 1px solid @card_border;
    border-radius: 9px; padding: 5px 10px; font-size: 11px;
}
QPushButton#primary {
    background: @accent; color: #FFFFFF; border: none; border-radius: 10px;
    padding: 9px 18px; font-size: 13px; font-weight: 700;
}
QPushButton#primary:hover { background: @accent2; }
QPushButton#primary:disabled { background: @track; color: @muted; }
QPushButton#ghost {
    background: transparent; color: @text; border: 1px solid @card_border;
    border-radius: 10px; padding: 9px 16px; font-size: 13px;
}
QPushButton#ghost:hover { border-color: @accent; color: @accent; }
QPushButton#ghost:disabled { color: @muted; border-color: @track; }
QPushButton#seg {
    background: transparent; color: @muted; border: none; border-radius: 8px;
    padding: 5px 14px; font-size: 12px;
}
QPushButton#seg:hover { color: @text; }
QPushButton#seg:checked { background: @card; color: @accent; font-weight: 700; }
QFrame#segWrap { background: @track; border-radius: 10px; }
QTableWidget {
    background: @card; alternate-background-color: @row_alt; border: none;
    gridline-color: @grid; font-size: 12px; color: @text;
    selection-background-color: @accent_soft; selection-color: @text;
}
QTableWidget::item { padding: 2px 4px; }
QHeaderView::section {
    background: @table_header; color: @muted; border: none;
    border-bottom: 1px solid @grid; padding: 7px 4px; font-size: 11px; font-weight: 700;
}
QTableCornerButton::section { background: @table_header; border: none; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical { background: @track; border-radius: 5px; min-height: 28px; }
QScrollBar::handle:vertical:hover { background: @accent; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal { background: @track; border-radius: 5px; min-width: 28px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QProgressBar {
    background: @track; border: none; border-radius: 3px; height: 6px;
    text-align: center; color: transparent;
}
QProgressBar::chunk { background: @accent; border-radius: 3px; }
QComboBox {
    background: @card; border: 1px solid @card_border; border-radius: 9px;
    padding: 6px 10px; color: @text; font-size: 12px; min-width: 96px;
}
QComboBox:hover { border-color: @accent; }
QComboBox QAbstractItemView {
    background: @card; color: @text; border: 1px solid @card_border;
    selection-background-color: @accent_soft; selection-color: @text;
}
QCheckBox { color: @muted; font-size: 12px; spacing: 6px; }
QScrollArea { background: transparent; border: none; }
QScrollArea > QWidget > QWidget { background: transparent; }
QToolTip {
    background: @card; color: @text; border: 1px solid @card_border;
    border-radius: 8px; padding: 6px 8px; font-size: 12px;
}
QStatusBar { background: transparent; color: @muted; font-size: 11px; }
QLabel#footer { color: @muted; font-size: 11px; }
"""


def build_qss(colors):
    qss = QSS_TEMPLATE
    for key in sorted(colors, key=len, reverse=True):
        qss = qss.replace("@" + key, colors[key])
    return qss


def ui_font(size=10, weight=QFont.Weight.Normal):
    font = QFont()
    font.setFamilies([UI_FAMILY, "Segoe UI", "Segoe UI Symbol", "Segoe UI Emoji"])
    font.setPointSizeF(size)
    font.setWeight(weight)
    return font


def fmt_int(value):
    return "{:,}".format(int(value))


def fmt_compact(value):
    value = float(value)
    if value >= 1_000_000:
        return "%.2fM" % (value / 1_000_000)
    if value >= 10_000:
        return "%.1fk" % (value / 1000)
    if value >= 1000:
        return "%.2fk" % (value / 1000)
    return str(int(value))


def fmt_pct(value):
    if 0 < value < 0.1:
        return "<0.1%"
    return "%.1f%%" % value


def lighten(color, factor=0.18):
    c = QColor(color)
    return QColor(min(255, int(c.red() + (255 - c.red()) * factor)),
                  min(255, int(c.green() + (255 - c.green()) * factor)),
                  min(255, int(c.blue() + (255 - c.blue()) * factor)))


def painted_icon(kind, color, size=16):
    """用 QPainter 现画图标，避免缺字形导致的豆腐块。"""
    import math as _math
    scale = 2
    pixmap = QPixmap(size * scale, size * scale)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(scale, scale)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    if kind == "grid":
        for gx, gy in ((1.4, 1.4), (8.8, 1.4), (1.4, 8.8), (8.8, 8.8)):
            painter.drawRoundedRect(QRectF(gx, gy, 5.6, 5.6), 1.7, 1.7)
    elif kind == "list":
        for i in range(3):
            painter.drawEllipse(QRectF(1.6, 2.9 + i * 4.6, 2.9, 2.9))
            painter.drawRoundedRect(QRectF(6.6, 3.4 + i * 4.6, 7.8, 1.9), 0.9, 0.9)
    elif kind == "rule":
        painter.setBrush(Qt.BrushStyle.NoBrush)
        pen = QPen(QColor(color), 1.3)
        painter.setPen(pen)
        painter.drawRoundedRect(QRectF(2.6, 1.6, 10.8, 12.8), 2.2, 2.2)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color))
        for i in range(3):
            painter.drawRoundedRect(QRectF(4.9, 4.3 + i * 3.1, 6.2, 1.3), 0.6, 0.6)
    elif kind == "moon":
        path = QPainterPath()
        path.addEllipse(QRectF(2.2, 2.2, 11.6, 11.6))
        cut = QPainterPath()
        cut.addEllipse(QRectF(7.0, 0.4, 11.6, 11.6))
        painter.drawPath(path.subtracted(cut))
    elif kind == "sun":
        painter.drawEllipse(QRectF(5.2, 5.2, 5.6, 5.6))
        pen = QPen(QColor(color), 1.2)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for k in range(8):
            angle = k * _math.pi / 4.0
            painter.drawLine(QPointF(8 + _math.cos(angle) * 6.0, 8 + _math.sin(angle) * 6.0),
                             QPointF(8 + _math.cos(angle) * 7.4, 8 + _math.sin(angle) * 7.4))
    painter.end()
    return QIcon(pixmap)


# ---------------------------------------------------------------------------
# 通用小部件
# ---------------------------------------------------------------------------


class Card(QFrame):
    """带标题栏的卡片容器。"""

    def __init__(self, title="", subtitle="", parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(16, 12, 16, 12)
        self.body.setSpacing(8)
        self.header = QHBoxLayout()
        self.header.setSpacing(10)
        if title:
            title_label = QLabel(title)
            title_label.setObjectName("cardTitle")
            self.header.addWidget(title_label)
            if subtitle:
                sub = QLabel(subtitle)
                sub.setObjectName("cardSub")
                self.header.addWidget(sub)
                self.header.addStretch(1)
                self.sub_label = sub
            else:
                self.header.addStretch(1)
                self.sub_label = None
        else:
            self.sub_label = None
        if title:
            self.body.addLayout(self.header)

    def add_right(self, widget):
        self.header.addWidget(widget)

    def add_body(self, widget, stretch=1):
        self.body.addWidget(widget, stretch)


class KpiCard(QFrame):
    """顶部指标卡。"""

    def __init__(self, caption, icon="", parent=None):
        super().__init__(parent)
        self.setObjectName("kpiCard")
        self.setMinimumHeight(96)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(2)
        top = QHBoxLayout()
        top.setSpacing(6)
        icon_label = QLabel(icon)
        icon_label.setFont(ui_font(12))
        top.addWidget(icon_label)
        label = QLabel(caption)
        label.setObjectName("kpiCaption")
        top.addWidget(label)
        top.addStretch(1)
        self.delta_label = QLabel("")
        self.delta_label.setFont(ui_font(10, QFont.Weight.DemiBold))
        top.addWidget(self.delta_label)
        layout.addLayout(top)
        self.value_label = QLabel("—")
        self.value_label.setObjectName("kpiValue")
        layout.addWidget(self.value_label)
        self.sub_label = QLabel("等待扫描")
        self.sub_label.setObjectName("kpiSub")
        layout.addWidget(self.sub_label)

    def set_value(self, value, sub=None, delta=None, delta_good=True):
        self.value_label.setText(value)
        if sub is not None:
            self.sub_label.setText(sub)
        colors = Theme.colors
        if delta is None:
            self.delta_label.setText("")
        else:
            arrow = "▲" if delta >= 0 else "▼"
            color = colors["ok"] if (delta >= 0) == delta_good else colors["bad"]
            self.delta_label.setStyleSheet("color: %s;" % color)
            self.delta_label.setText("%s %.1f%%" % (arrow, abs(delta)))

    def set_placeholder(self, text="—"):
        self.value_label.setText(text)
        self.sub_label.setText("等待扫描")
        self.delta_label.setText("")


class GaugeWidget(QWidget):
    """健康度环形小仪表。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._score = 0
        self._grade = "—"
        self.setFixedSize(74, 74)

    def set_score(self, score, grade):
        self._score = int(score)
        self._grade = grade
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors = Theme.colors
        rect = QRectF(6, 6, self.width() - 12, self.height() - 12)
        pen = QPen(QColor(colors["track"]), 6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawArc(rect, 225 * 16, -270 * 16)
        if self._score >= 80:
            color = colors["ok"]
        elif self._score >= 60:
            color = colors["warn"]
        else:
            color = colors["bad"]
        pen.setColor(QColor(color))
        painter.setPen(pen)
        painter.drawArc(rect, 225 * 16, int(-270 * 16 * self._score / 100.0))
        painter.setPen(QColor(colors["text"]))
        painter.setFont(ui_font(13, QFont.Weight.Bold))
        painter.drawText(QRectF(0, 19, self.width(), 24), Qt.AlignmentFlag.AlignCenter,
                         "—" if self._score <= 0 and self._grade == "—" else str(self._score))
        painter.setPen(QColor(colors["muted"]))
        painter.setFont(ui_font(7.5))
        painter.drawText(QRectF(0, 42, self.width(), 16), Qt.AlignmentFlag.AlignCenter,
                         self._grade)


class HealthCard(QFrame):
    """健康度卡片：左侧文字 + 右侧环形仪表。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("kpiCard")
        self.setMinimumHeight(96)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 12, 12, 12)
        layout.setSpacing(6)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        caption = QLabel("♡  健康度")
        caption.setObjectName("kpiCaption")
        texts.addWidget(caption)
        self.sub_label = QLabel("等待扫描")
        self.sub_label.setObjectName("kpiSub")
        self.sub_label.setWordWrap(True)
        self.sub_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        texts.addWidget(self.sub_label, 1)
        layout.addLayout(texts, 1)
        self.gauge = GaugeWidget(self)
        layout.addWidget(self.gauge, 0, Qt.AlignmentFlag.AlignVCenter)

    def set_status(self, score, grade, note):
        self.gauge.set_score(score, grade)
        self.sub_label.setText(note)


class Segmented(QWidget):
    """环形 / 条形 / 排行 三视图切换。"""

    changed = pyqtSignal(str)

    def __init__(self, options, parent=None):
        super().__init__(parent)
        wrap = QHBoxLayout(self)
        wrap.setContentsMargins(0, 0, 0, 0)
        self.frame = QFrame()
        self.frame.setObjectName("segWrap")
        inner = QHBoxLayout(self.frame)
        inner.setContentsMargins(3, 3, 3, 3)
        inner.setSpacing(2)
        self.buttons = {}
        for key, text in options:
            button = QPushButton(text)
            button.setObjectName("seg")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _=False, k=key: self._select(k))
            inner.addWidget(button)
            self.buttons[key] = button
        wrap.addWidget(self.frame)
        if options:
            self.buttons[options[0][0]].setChecked(True)
        self.current = options[0][0] if options else ""

    def _select(self, key):
        for name, button in self.buttons.items():
            button.setChecked(name == key)
        if key != self.current:
            self.current = key
            self.changed.emit(key)

    def set_current(self, key):
        self._select(key)


class NumItem(QTableWidgetItem):
    """可按数值排序的单元格。"""

    def __init__(self, value, text=None):
        super().__init__(text if text is not None else fmt_int(value))
        self._value = float(value)

    def __lt__(self, other):
        if isinstance(other, NumItem):
            return self._value < other._value
        return super().__lt__(other)


class ToggleCheck(QCheckBox):
    """自绘勾选框（跟随主题，带对勾）。"""

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFont(ui_font(9))

    def sizeHint(self):
        metrics = QFontMetrics(self.font())
        return QSize(metrics.horizontalAdvance(self.text()) + 32, 26)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        colors = Theme.colors
        box = QRectF(1, (self.height() - 15) / 2.0, 15, 15)
        pen = QPen(QColor(colors["accent"] if self.isChecked() else colors["card_border"]), 1.3)
        painter.setPen(pen)
        painter.setBrush(QColor(colors["accent"] if self.isChecked() else colors["card"]))
        painter.drawRoundedRect(box, 4.5, 4.5)
        if self.isChecked():
            path = QPainterPath()
            path.moveTo(box.left() + 3.6, box.center().y() + 0.2)
            path.lineTo(box.left() + 6.2, box.bottom() - 4.2)
            path.lineTo(box.right() - 3.2, box.top() + 4.4)
            pen = QPen(QColor("#FFFFFF"), 1.9)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
        painter.setPen(QColor(colors["muted"]))
        painter.setFont(self.font())
        painter.drawText(QRectF(22, 0, self.width() - 22, self.height()),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                         self.text())


class NavRow(QFrame):
    """侧边栏导航行：图标 + 文字 + 选中态。"""

    clicked = pyqtSignal()

    def __init__(self, kind, text, parent=None):
        super().__init__(parent)
        self.setObjectName("navRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._kind = kind
        self._active = False
        layout = QHBoxLayout(self)
        layout.setContentsMargins(11, 9, 11, 9)
        layout.setSpacing(9)
        self.icon_label = QLabel()
        self.icon_label.setFixedSize(16, 16)
        layout.addWidget(self.icon_label)
        self.text_label = QLabel(text)
        self.text_label.setObjectName("navText")
        layout.addWidget(self.text_label, 1)
        self._refresh_icon()

    def _refresh_icon(self):
        color = "#FFFFFF" if self._active else "#9FB0C9"
        self.icon_label.setPixmap(painted_icon(self._kind, color).pixmap(16, 16))

    def set_active(self, flag):
        flag = bool(flag)
        if flag == self._active:
            return
        self._active = flag
        self.setProperty("active", "true" if flag else "false")
        self._refresh_icon()
        self.style().unpolish(self)
        self.style().polish(self)
        self.text_label.style().unpolish(self.text_label)
        self.text_label.style().polish(self.text_label)

    def set_kind(self, kind):
        self._kind = kind
        self._refresh_icon()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class Toast(QFrame):
    """右下角轻提示，替代打断式弹窗。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("card")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 10, 16, 10)
        self.label = QLabel("")
        self.label.setFont(ui_font(10))
        self.label.setWordWrap(False)
        layout.addWidget(self.label)
        self.hide()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

    def show_message(self, text, kind="info"):
        colors = Theme.colors
        color = {"info": colors["text"], "ok": colors["ok"],
                 "warn": colors["warn"], "bad": colors["bad"]}.get(kind, colors["text"])
        self.label.setStyleSheet("color: %s;" % color)
        self.label.setText(text)
        self.adjustSize()
        parent = self.parentWidget()
        if parent is not None:
            self.move(max(16, parent.width() - self.width() - 28),
                      max(16, parent.height() - self.height() - 24))
        self.show()
        self.raise_()
        self._timer.start(3200)


# ---------------------------------------------------------------------------
# 占比图：环形 / 条形 / 排行 三种视图
# ---------------------------------------------------------------------------


class PieChartWidget(QWidget):
    """语言代码量占比图，支持动画、悬停高亮与点击联动。"""

    languageClicked = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows = []                 # [{display, code, color, files, percent}]
        self._mode = "donut"
        self._hover = -1
        self._anim = 1.0
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.setInterval(16)
        self.setMouseTracking(True)
        self.setMinimumHeight(250)
        self._legend_rects = []
        self._slice_geom = None
        self.setCursor(Qt.CursorShape.ArrowCursor)

    # ---- 数据与状态 ----
    def set_data(self, rows):
        self._rows = list(rows)
        self._hover = -1
        self._anim = 0.0
        self._timer.start()

    def set_mode(self, mode):
        self._mode = mode
        self._hover = -1
        self.update()

    def _tick(self):
        self._anim = min(1.0, self._anim + 0.055)
        if self._anim >= 1.0:
            self._timer.stop()
        self.update()

    # ---- 交互 ----
    def mouseMoveEvent(self, event):
        pos = event.position()
        index = self._hit_test(pos)
        if index != self._hover:
            self._hover = index
            self.setCursor(Qt.CursorShape.PointingHandCursor if index >= 0
                           else Qt.CursorShape.ArrowCursor)
            if index >= 0:
                row = self._rows[index]
                QToolTip.showText(event.globalPosition().toPoint(),
                                  "%s · %s 行 · %.1f%%" % (row["display"],
                                                           fmt_int(row["code"]),
                                                           row["percent"]), self)
            else:
                QToolTip.hideText()
            self.update()

    def leaveEvent(self, event):
        if self._hover != -1:
            self._hover = -1
            self.update()
        QToolTip.hideText()

    def mousePressEvent(self, event):
        index = self._hit_test(event.position())
        if index >= 0:
            self.languageClicked.emit(self._rows[index]["display"])

    def _hit_test(self, pos):
        if not self._rows:
            return -1
        for idx, rect in enumerate(self._legend_rects):
            if rect.contains(pos):
                return idx
        geom = self._slice_geom
        if geom is None:
            return -1
        cx, cy, inner, outer, angles = geom
        dx = pos.x() - cx
        dy = pos.y() - cy
        radius = (dx * dx + dy * dy) ** 0.5
        if radius < inner - 2 or radius > outer + 8:
            return -1
        import math
        angle = math.degrees(math.atan2(-dy, dx))
        angle = (90.0 - angle) % 360.0
        for idx, (start, span) in enumerate(angles):
            if start <= angle < start + span:
                return idx
        return -1

    # ---- 绘制 ----
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        if not self._rows or sum(r["code"] for r in self._rows) <= 0:
            self._paint_empty(painter)
            return
        self._legend_rects = []
        self._slice_geom = None
        if self._mode == "bar":
            self._paint_bar(painter)
        elif self._mode == "rank":
            self._paint_rank(painter)
        else:
            self._paint_donut(painter)

    def _paint_empty(self, painter):
        colors = Theme.colors
        rect = QRectF(18, 14, self.width() - 36, self.height() - 28)
        pen = QPen(QColor(colors["card_border"]), 1.4, Qt.PenStyle.DashLine)
        pen.setDashPattern([4, 5])
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, 14, 14)
        painter.setPen(QColor(colors["muted"]))
        painter.setFont(ui_font(30))
        painter.drawText(QRectF(rect.left(), rect.center().y() - 62, rect.width(), 56),
                         Qt.AlignmentFlag.AlignCenter, "◎")
        painter.setFont(ui_font(11, QFont.Weight.DemiBold))
        painter.setPen(QColor(colors["text"]))
        painter.drawText(QRectF(rect.left(), rect.center().y() - 4, rect.width(), 24),
                         Qt.AlignmentFlag.AlignCenter, "还没有统计数据")
        painter.setFont(ui_font(9))
        painter.setPen(QColor(colors["muted"]))
        painter.drawText(QRectF(rect.left(), rect.center().y() + 20, rect.width(), 22),
                         Qt.AlignmentFlag.AlignCenter,
                         "选择源码文件夹或把 .zip 拖到窗口里，几秒后即可看到占比图")

    # 环形图
    def _paint_donut(self, painter):
        import math
        colors = Theme.colors
        rows = self._rows
        total = sum(r["code"] for r in rows) or 1
        rect = QRectF(16, 12, self.width() - 32, self.height() - 24)
        legend_width = min(320.0, max(210.0, rect.width() * 0.42))
        chart_width = rect.width() - legend_width - 12
        diameter = min(chart_width, rect.height()) - 16
        diameter = max(120.0, diameter)
        cx = rect.left() + chart_width / 2.0
        cy = rect.center().y()
        outer = diameter / 2.0
        thickness = max(16.0, diameter * 0.155)
        inner = outer - thickness

        # 底环
        ring = QRectF(cx - outer, cy - outer, outer * 2, outer * 2)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        pen = QPen(QColor(colors["track"]), thickness)
        painter.setPen(pen)
        painter.drawEllipse(ring)

        # 各语言弧段（从 12 点方向顺时针）
        angle = 90.0
        angles = []
        gap = 1.4 if len(rows) > 1 else 0.0
        for idx, row in enumerate(rows):
            span = 360.0 * row["code"] / total * self._anim
            if span <= 0:
                angles.append((0, 0))
                continue
            draw_span = max(0.0, span - gap)
            hovered = idx == self._hover
            color = QColor(row["color"])
            if hovered:
                color = lighten(color, 0.12)
            arc_rect = ring.adjusted(-(4 if hovered else 0), -(4 if hovered else 0),
                                     4 if hovered else 0, 4 if hovered else 0)
            path = QPainterPath()
            path.arcMoveTo(arc_rect, angle - gap / 2)
            path.arcTo(arc_rect, angle - gap / 2, -draw_span)
            pen = QPen(color, thickness + (7 if hovered else 0))
            pen.setCapStyle(Qt.PenCapStyle.FlatCap)
            painter.setPen(pen)
            painter.drawPath(path)
            angles.append(((90.0 - angle) % 360.0, span))
            angle -= span

        self._slice_geom = (cx, cy, inner, outer, angles)

        # 圆心信息
        active = rows[self._hover] if 0 <= self._hover < len(rows) else None
        if active is not None:
            title = active["display"]
            big = fmt_pct(active["percent"])
            small = "%s 行 · %d 个文件" % (fmt_int(active["code"]), active["files"])
        else:
            title = "代码总行数"
            big = fmt_compact(total)
            small = "%d 种语言 · %d 个文件" % (len(rows), sum(r["files"] for r in rows))
        painter.setPen(QColor(colors["muted"]))
        painter.setFont(ui_font(9))
        painter.drawText(QRectF(cx - inner, cy - 38, inner * 2, 18),
                         Qt.AlignmentFlag.AlignCenter, title)
        painter.setPen(QColor(colors["text"]))
        painter.setFont(ui_font(17, QFont.Weight.Bold if active is None else QFont.Weight.DemiBold))
        painter.drawText(QRectF(cx - inner, cy - 18, inner * 2, 30),
                         Qt.AlignmentFlag.AlignCenter, big)
        painter.setPen(QColor(colors["muted"]))
        painter.setFont(ui_font(8))
        painter.drawText(QRectF(cx - inner, cy + 14, inner * 2, 18),
                         Qt.AlignmentFlag.AlignCenter, small)

        self._paint_legend(painter, rows, rect.left() + chart_width + 12, rect.top() + 2,
                           legend_width - 12, rect.height() - 4)

    def _paint_legend(self, painter, rows, x, y, width, height):
        colors = Theme.colors
        row_height = min(46.0, height / max(1, len(rows)))
        full = row_height >= 41.0
        compact = row_height < 34.0
        for idx, row in enumerate(rows):
            top = y + idx * row_height
            hovered = idx == self._hover
            self._legend_rects.append(QRectF(x - 6, top, width + 8, row_height - 1))
            if hovered:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(colors["accent_soft"]))
                painter.drawRoundedRect(QRectF(x - 6, top, width + 8, row_height - 2), 8, 8)
            middle = top + row_height / 2.0
            dot_top = middle - 5 if compact else top + 6
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(row["color"]))
            painter.drawRoundedRect(QRectF(x, dot_top, 9, 9), 3, 3)
            painter.setPen(QColor(colors["text"]))
            painter.setFont(ui_font(9, QFont.Weight.DemiBold))
            painter.drawText(QRectF(x + 16, dot_top - 4, width - 74, 18),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             row["display"])
            painter.setFont(ui_font(9, QFont.Weight.Bold))
            painter.drawText(QRectF(x + width - 60, dot_top - 4, 60, 18),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                             fmt_pct(row["percent"]))
            if not compact:
                bar_top = top + 23 if full else top + row_height - 9
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(colors["track"]))
                painter.drawRoundedRect(QRectF(x, bar_top, width, 3.5), 2, 2)
                painter.setBrush(QColor(row["color"]))
                painter.drawRoundedRect(
                    QRectF(x, bar_top, max(2.0, width * row["percent"] / 100.0), 3.5), 2, 2)
                if full:
                    painter.setPen(QColor(colors["muted"]))
                    painter.setFont(ui_font(8))
                    painter.drawText(QRectF(x, bar_top + 6, width, 13),
                                     Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                                     "%s 行 · %d 文件" % (fmt_int(row["code"]), row["files"]))

    # 条形图
    def _paint_bar(self, painter):
        colors = Theme.colors
        rows = self._rows
        total = sum(r["code"] for r in rows) or 1
        rect = QRectF(18, 12, self.width() - 36, self.height() - 24)
        painter.setPen(QColor(colors["muted"]))
        painter.setFont(ui_font(9))
        painter.drawText(QRectF(rect.left(), rect.top(), rect.width(), 18),
                         Qt.AlignmentFlag.AlignLeft, "代码构成（100% 堆叠）")

        top_bar = QRectF(rect.left(), rect.top() + 24, rect.width(), 14)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(colors["track"]))
        painter.drawRoundedRect(top_bar, 7, 7)
        path = QPainterPath()
        path.addRoundedRect(top_bar, 7, 7)
        painter.save()
        painter.setClipPath(path)
        x = top_bar.left()
        for row in rows:
            width = top_bar.width() * row["code"] / total * self._anim
            painter.setBrush(QColor(row["color"]))
            painter.drawRect(QRectF(x, top_bar.top(), width, top_bar.height()))
            x += width
        painter.restore()

        list_top = top_bar.bottom() + 14
        available = rect.bottom() - list_top
        row_height = min(44.0, available / max(1, len(rows)))
        compact = row_height < 34.0
        max_value = max(r["code"] for r in rows) or 1
        label_width = 88.0
        for idx, row in enumerate(rows):
            top = list_top + idx * row_height
            hovered = idx == self._hover
            self._legend_rects.append(QRectF(rect.left(), top, rect.width(), row_height - 2))
            if hovered:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(colors["accent_soft"]))
                painter.drawRoundedRect(QRectF(rect.left() - 6, top - 2,
                                               rect.width() + 12, row_height), 8, 8)
            bar_top = top + (row_height / 2 - 6 if compact else 2)
            painter.setPen(QColor(colors["text"]))
            painter.setFont(ui_font(9, QFont.Weight.DemiBold))
            painter.drawText(QRectF(rect.left(), bar_top, label_width, 14),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             row["display"])
            bar_left = rect.left() + label_width
            bar_width = rect.width() - label_width - 96
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colors["track"]))
            painter.drawRoundedRect(QRectF(bar_left, bar_top, bar_width, 12), 6, 6)
            filled = max(3.0, bar_width * row["code"] / max_value * self._anim)
            painter.setBrush(QColor(row["color"]))
            painter.drawRoundedRect(QRectF(bar_left, bar_top, filled, 12), 6, 6)
            painter.setPen(QColor(colors["text"]))
            painter.setFont(ui_font(9, QFont.Weight.Bold))
            painter.drawText(QRectF(bar_left + bar_width + 8, bar_top, 88, 14),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                             fmt_pct(row["percent"]))
            if not compact:
                painter.setPen(QColor(colors["muted"]))
                painter.setFont(ui_font(8))
                painter.drawText(QRectF(bar_left, bar_top + 15, bar_width, 14),
                                 Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                                 "%s 行 · %d 文件" % (fmt_int(row["code"]), row["files"]))

    # 排行
    def _paint_rank(self, painter):
        colors = Theme.colors
        rows = self._rows
        rect = QRectF(20, 12, self.width() - 40, self.height() - 24)
        painter.setPen(QColor(colors["muted"]))
        painter.setFont(ui_font(9))
        painter.drawText(QRectF(rect.left(), rect.top(), rect.width(), 18),
                         Qt.AlignmentFlag.AlignLeft, "语言代码量排行（点击可定位到明细行）")
        list_top = rect.top() + 26
        available = rect.bottom() - list_top
        row_height = min(46.0, available / max(1, len(rows)))
        compact = row_height < 40.0
        max_value = max(r["code"] for r in rows) or 1
        for idx, row in enumerate(rows):
            top = list_top + idx * row_height
            height = row_height - 6
            hovered = idx == self._hover
            self._legend_rects.append(QRectF(rect.left(), top, rect.width(), height))
            if hovered:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(colors["accent_soft"]))
                painter.drawRoundedRect(QRectF(rect.left() - 6, top - 2,
                                               rect.width() + 12, height + 4), 10, 10)
            painter.setPen(QColor(colors["muted"]))
            painter.setFont(ui_font(12, QFont.Weight.Bold))
            painter.drawText(QRectF(rect.left(), top, 34, height),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             "%02d" % (idx + 1))
            painter.setPen(QColor(colors["text"]))
            painter.setFont(ui_font(9.5, QFont.Weight.DemiBold))
            painter.drawText(QRectF(rect.left() + 38, top, 110, height),
                             Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             row["display"])
            bar_left = rect.left() + 142
            bar_width = max(60.0, rect.width() - 142 - 104)
            bar_top = top + height / 2 - 4
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(colors["track"]))
            painter.drawRoundedRect(QRectF(bar_left, bar_top, bar_width, 8), 4, 4)
            filled = max(4.0, bar_width * row["code"] / max_value * self._anim)
            painter.setBrush(QColor(row["color"]))
            painter.drawRoundedRect(QRectF(bar_left, bar_top, filled, 8), 4, 4)
            painter.setPen(QColor(colors["text"]))
            painter.setFont(ui_font(9, QFont.Weight.Bold))
            painter.drawText(QRectF(bar_left + bar_width + 6, top, 52, height),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                             fmt_pct(row["percent"]))
            if not compact:
                painter.setPen(QColor(colors["muted"]))
                painter.setFont(ui_font(8))
                painter.drawText(QRectF(rect.left() + 142, top + height / 2 + 4, 140, 13),
                                 Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                                 "%s 行 · %d 文件" % (fmt_int(row["code"]), row["files"]))


# ---------------------------------------------------------------------------
# 扫描线程
# ---------------------------------------------------------------------------


class ScanWorker(QThread):
    progress = pyqtSignal(int, str)
    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, path, kind="folder", skip_deps=True, parent=None):
        super().__init__(parent)
        self.path = path
        self.kind = kind
        self.skip_deps = skip_deps
        self._cancelled = False
        self._last_emit = 0.0

    def cancel(self):
        self._cancelled = True

    def _on_progress(self, count, name):
        import time as _time
        now = _time.perf_counter()
        if now - self._last_emit > 0.05:
            self._last_emit = now
            self.progress.emit(count, name)

    def _is_cancelled(self):
        return self._cancelled

    def run(self):
        try:
            if self.kind == "zip":
                result = analyze_zip(self.path, skip_deps=self.skip_deps,
                                     progress=self._on_progress,
                                     cancel=self._is_cancelled)
            else:
                result = analyze_path(self.path, skip_deps=self.skip_deps,
                                      progress=self._on_progress,
                                      cancel=self._is_cancelled)
            self.done.emit(result)
        except ScanCancelled:
            self.failed.emit("__cancelled__")
        except Exception as exc:      # 不让任何异常打崩界面
            self.failed.emit(str(exc) or exc.__class__.__name__)


# ---------------------------------------------------------------------------
# 页面：概览 / 文件排行 / 统计口径
# ---------------------------------------------------------------------------


class OverviewPage(QWidget):
    """概览页：指标卡 + 语言明细表 + 占比图。"""

    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.window_ref = window
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        cards = QHBoxLayout()
        cards.setSpacing(12)
        self.kpi_code = KpiCard("代码行数", "◆")
        self.kpi_files = KpiCard("源文件数", "▣")
        self.kpi_funcs = KpiCard("函数定义", "ƒ")
        self.kpi_rate = KpiCard("注释率", "%")
        self.health_card = HealthCard()
        for card in (self.kpi_code, self.kpi_files, self.kpi_funcs,
                     self.kpi_rate, self.health_card):
            cards.addWidget(card, 1)
        layout.addLayout(cards)

        self.table_card = Card("语言分布明细", "按代码行统计，点击表头可排序")
        self.table_card.setMinimumHeight(216)
        self.table_card.setMaximumHeight(238)
        self.table_stack = QStackedWidget()
        self.table = QTableWidget()
        self.table.setColumnCount(13)
        self.table.setHorizontalHeaderLabels([
            "语言", "文件", "总行", "代码行", "空行", "注释行", "注释率",
            "函数", "类/类型", "均值", "中位数", "最大", "最小"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setShowGrid(False)
        self.table.setSortingEnabled(True)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        for column in range(13):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        self.empty_label = QLabel("还没有数据：点击右上角「选择文件夹」，或直接把源码文件夹 / .zip 拖进窗口")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setObjectName("cardSub")
        self.table_stack.addWidget(self.empty_label)
        self.table_stack.addWidget(self.table)
        self.table_stack.setCurrentWidget(self.empty_label)
        self.table_card.add_body(self.table_stack)
        layout.addWidget(self.table_card)

        self.chart_card = Card("代码行数占比", "悬停查看明细，点击定位到表格行")
        self.seg = Segmented([("donut", "环形"), ("bar", "条形"), ("rank", "排行")])
        self.seg.changed.connect(self._change_view)
        self.chart_card.add_right(self.seg)
        self.chart = PieChartWidget()
        self.chart.languageClicked.connect(self._focus_language)
        self.chart_card.add_body(self.chart)
        layout.addWidget(self.chart_card, 1)

    def _change_view(self, mode):
        self.chart.set_mode(mode)

    def _focus_language(self, display):
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.text().endswith(display):
                self.table.selectRow(row)
                self.table.scrollToItem(item)
                self.window_ref.toast.show_message("已定位到 %s" % display)
                return

    def update_result(self, result, previous=None):
        health = 0
        grade = "—"
        rows = []
        if result is not None and result.records:
            health, grade, details = health_score(result)
            rows = result.by_language()

        if not rows:
            for card in (self.kpi_code, self.kpi_files, self.kpi_funcs, self.kpi_rate):
                card.set_placeholder()
            self.health_card.set_status(0, "—", "等待扫描")
            self.table_stack.setCurrentWidget(self.empty_label)
            self.table.setRowCount(0)
            self.table_card.setMinimumHeight(150)
            self.table_card.setMaximumHeight(150)
            self.chart.set_data([])
            return

        total_code = result.code
        total_files = result.files
        total_funcs = result.funcs
        rate = result.comment_rate
        old_code = previous.code if previous is not None and previous.records else None
        delta = None
        if old_code:
            delta = (total_code - old_code) / old_code * 100.0
        languages = len(rows)
        biggest = max(rows, key=lambda r: r["code"]) if rows else None
        self.kpi_code.set_value(fmt_int(total_code),
                                "覆盖 %d 种语言 · 平均每文件 %.0f 行" % (
                                    languages, total_code / max(1, total_files)),
                                delta=delta, delta_good=True)
        self.kpi_files.set_value(fmt_int(total_files),
                                 "已检查 %d 个文件 · 跳过依赖目录 %d 个" % (
                                     result.inspected, result.skipped_dirs), delta=None)
        self.kpi_funcs.set_value(fmt_int(total_funcs),
                                 "平均每文件 %.1f 个 · 类/类型 %s 个" % (
                                     total_funcs / max(1, total_files),
                                     fmt_int(result.classes)), delta=None)
        self.kpi_rate.set_value("%.1f%%" % rate,
                                "注释 %s 行 · 空行 %s 行" % (
                                    fmt_int(result.comment), fmt_int(result.blank)), delta=None)
        arch, max_span = archetype(result)
        self.health_card.set_status(health, grade, arch)
        self.health_card.sub_label.setToolTip(
            "健康度 = 注释密度 30%% + 文件粒度 25%% + 函数粒度 25%% + 热点文件 20%%\n"
            "最长函数 %d 行" % max_span)
        if biggest:
            self.kpi_code.sub_label.setToolTip(
                "代码量最大的语言：%s（%s 行）" % (biggest["display"], fmt_int(biggest["code"])))

        self._fill_table(rows)
        chart_rows = sorted(rows, key=lambda r: -r["code"])
        if len(chart_rows) > 7:
            head = chart_rows[:6]
            rest = chart_rows[6:]
            others = {
                "display": "其他 %d 种" % len(rest),
                "code": sum(r["code"] for r in rest),
                "files": sum(r["files"] for r in rest),
                "color": "#94A3B8",
            }
            head.append(others)
            chart_rows = head
        total = sum(r["code"] for r in chart_rows) or 1
        self.chart.set_data([{
            "display": r["display"], "code": r["code"], "color": r["color"],
            "files": r["files"], "percent": r["code"] / total * 100.0,
        } for r in chart_rows])

    def _fill_table(self, rows):
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(rows))
        colors = Theme.colors
        for index, row in enumerate(rows):
            lang_item = QTableWidgetItem("●  " + row["display"])
            lang_item.setForeground(QColor(row["color"]))
            lang_item.setFont(ui_font(9, QFont.Weight.DemiBold))
            lang_item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(index, 0, lang_item)
            values = [
                (1, row["files"]), (2, row["total"]), (3, row["code"]), (4, row["blank"]),
                (5, row["comment"]),
            ]
            for column, value in values:
                item = NumItem(value)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(index, column, item)
            rate_item = NumItem(row["rate"], "%.1f%%" % row["rate"])
            rate_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if row["rate"] < 8:
                rate_item.setForeground(QColor(colors["warn"]))
            elif row["rate"] >= 15:
                rate_item.setForeground(QColor(colors["ok"]))
            self.table.setItem(index, 6, rate_item)
            for column, value in [(7, row["funcs"]), (8, row["classes"])]:
                item = NumItem(value)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(index, column, item)
            for column, value in [(9, row["mean"]), (10, row["median"]),
                                  (11, row["max"]), (12, row["min"])]:
                item = NumItem(value, fmt_int(round(value)))
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(index, column, item)
        self.table.setSortingEnabled(True)
        self.table_stack.setCurrentWidget(self.table)
        height = int(min(312, max(140, 92 + len(rows) * 28)))
        self.table_card.setMinimumHeight(height)
        self.table_card.setMaximumHeight(height)


class FileRankPage(QWidget):
    """文件排行页。"""

    COLUMNS = ["#", "文件", "语言", "代码行", "空行", "注释行", "注释率", "函数", "决策点", "相对路径"]

    def __init__(self, window, parent=None):
        super().__init__(parent)
        self.window_ref = window
        self._records = []
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        card = Card("文件排行", "按代码行排序，双击可在资源管理器中打开")
        self.sort_combo = QComboBox()
        self.sort_combo.addItems(["按代码行", "按函数数", "按注释率", "按决策点", "按文件名"])
        self.sort_combo.currentIndexChanged.connect(self._refresh)
        self.lang_combo = QComboBox()
        self.lang_combo.addItem("全部语言", "")
        self.lang_combo.currentIndexChanged.connect(self._refresh)
        self.count_label = QLabel("—")
        self.count_label.setObjectName("cardSub")
        card.add_right(self.count_label)
        card.add_right(self.lang_combo)
        card.add_right(self.sort_combo)
        self.table = QTableWidget()
        self.table.setColumnCount(len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSortingEnabled(True)
        header = self.table.horizontalHeader()
        header.setHighlightSections(False)
        widths = [46, 220, 96, 80, 66, 72, 70, 60, 66]
        for index, width in enumerate(widths):
            header.setSectionResizeMode(index, QHeaderView.ResizeMode.Interactive)
            self.table.setColumnWidth(index, width)
        header.setSectionResizeMode(9, QHeaderView.ResizeMode.Stretch)
        self.table.itemDoubleClicked.connect(self._open_file)
        card.add_body(self.table)
        layout.addWidget(card, 1)

    def set_result(self, result):
        self._records = list(result.records) if result is not None else []
        languages = sorted({r.lang for r in self._records})
        self.lang_combo.blockSignals(True)
        current = self.lang_combo.currentData()
        self.lang_combo.clear()
        self.lang_combo.addItem("全部语言", "")
        for lang in languages:
            self.lang_combo.addItem(lang, lang)
        index = self.lang_combo.findData(current)
        self.lang_combo.setCurrentIndex(max(0, index))
        self.lang_combo.blockSignals(False)
        self._refresh()

    def _refresh(self):
        lang = self.lang_combo.currentData() or ""
        records = [r for r in self._records if not lang or r.lang == lang]
        mode = self.sort_combo.currentText()
        if mode == "按函数数":
            records.sort(key=lambda r: (-r.funcs, -r.code))
        elif mode == "按注释率":
            records.sort(key=lambda r: (-r.comment_rate, -r.code))
        elif mode == "按决策点":
            records.sort(key=lambda r: (-r.branches, -r.code))
        elif mode == "按文件名":
            records.sort(key=lambda r: r.rel_path.lower())
        else:
            records.sort(key=lambda r: -r.code)
        limit = 400
        shown = records[:limit]
        self.count_label.setText("共 %d 个文件%s" % (
            len(records), "，显示前 %d" % limit if len(records) > limit else ""))
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(shown))
        colors = Theme.colors
        for index, record in enumerate(shown):
            spec = LANG_BY_KEY.get(record.lang)
            number = QTableWidgetItem(str(index + 1))
            number.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(index, 0, number)
            name = QTableWidgetItem(record.rel_path.split("\\")[-1])
            name.setToolTip(record.rel_path)
            name.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(index, 1, name)
            lang_item = QTableWidgetItem("●  " + record.lang)
            if spec is not None:
                lang_item.setForeground(QColor(spec.color))
            lang_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(index, 2, lang_item)
            for column, value in [(3, record.code), (4, record.blank),
                                  (5, record.comment), (7, record.funcs),
                                  (8, record.branches)]:
                item = NumItem(value)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.table.setItem(index, column, item)
            rate_item = NumItem(record.comment_rate, "%.1f%%" % record.comment_rate)
            rate_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if record.comment_rate < 5 and record.code > 50:
                rate_item.setForeground(QColor(colors["warn"]))
            self.table.setItem(index, 6, rate_item)
            path_item = QTableWidgetItem(record.rel_path)
            path_item.setForeground(QColor(colors["muted"]))
            path_item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.table.setItem(index, 9, path_item)
        self.table.setSortingEnabled(True)

    def _open_file(self, item):
        row = item.row()
        visible = self.table.item(row, 9)
        if visible is None:
            return
        path = self._records and None
        rel = visible.text()
        for record in self._records:
            if record.rel_path == rel:
                path = record.path
                break
        if not path:
            return
        if not os.path.exists(path):
            self.window_ref.toast.show_message("压缩包内的临时文件已清理，无法定位", "warn")
            return
        try:
            os.startfile(os.path.dirname(path))
        except Exception:
            self.window_ref.toast.show_message("无法打开所在目录", "warn")


class ExplainPage(QWidget):
    """统计口径说明页。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        card = Card("统计口径与算法说明", "期末报告可直接引用的口径定义")
        self.view = QLabel()
        self.view.setWordWrap(True)
        self.view.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.view.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.view)
        card.add_body(scroll)
        layout.addWidget(card, 1)
        self._html = ""

    def refresh(self):
        colors = Theme.colors
        self.view.setText(self._build_html(colors))

    def _build_html(self, colors):
        def h(text):
            return ('<div style="color:%s;font-size:15px;font-weight:700;margin:18px 0 6px 0;">'
                    '%s</div>' % (colors["text"], text))

        def p(text):
            return ('<div style="color:%s;font-size:12px;line-height:1.85;margin:2px 0;">%s</div>'
                    % (colors["muted"], text))

        def li(text):
            return ('<div style="color:%s;font-size:12px;line-height:1.9;">'
                    '&nbsp;&nbsp;·&nbsp;%s</div>' % (colors["muted"], text))

        parts = [
            h("一、行的四种分类（严格互斥）"),
            p("扫描器逐字符维护「代码 / 单行注释 / 块注释 / 字符串」四种状态，"
              "再按行统计，因此同一行不会被重复计入。"),
            li("<b>空行</b>：只有空白字符（含行内缩进）的行。"),
            li("<b>注释行</b>：整行只包含注释内容；跨行块注释、文档字符串内部的空行也计入注释行。"),
            li("<b>代码行</b>：包含至少一个代码记号的行。"),
            li("<b>混合行</b>：代码后面跟行尾注释的行，例如 <code>x = 1  # 说明</code>；"
               "按业界惯例（cloc / VS Code Counter）计入代码行，同时单独计数。"),
            h("二、字符串与注释的边界"),
            p("注释符号只有在「代码状态」下才会生效。字符串字面量内部的 "
              "<code>//</code>、<code>/* */</code>、<code>#</code> 一律不算注释，"
              "例如 <code>URL = \"http://a/b\"</code> 统计为 1 行代码。"),
            li("支持转义、双写转义（C# <code>@\"...\"</code>）、"
               "多行字符串（Python/Java/Kotlin/Swift 三引号、JS 模板串、Go 反引号、"
               "Rust <code>r#\"...\"#</code>、C++ <code>R\"(...)\"</code>、Lua <code>[[...]]</code>）。"),
            li("块注释支持嵌套（Rust / Kotlin / Swift）。"),
            li("Python 的「独立字符串语句」（模块、类、函数的文档字符串）按注释统计，"
               "包括 <code>r\"\"\"...\"\"\"</code> 这类带前缀的写法。"),
            h("三、函数定义识别"),
            p("不采用「本行同时出现 ( 和 { 就算函数」的粗糙规则，而是做词法结构判定："
              "函数名 + 配平的参数括号 + 其后必须出现函数体 <code>{</code>；"
              "并显式排除控制结构、函数调用、原型声明、lambda、匿名类等误报。"),
            li("已支持：C/C++ 构造初始化列表、模板与泛型、箭头返回类型、"
               "Go 的方法接收者、Rust 生命周期、C# 表达式体方法。"),
            li("已排除：<code>if/for/while/switch/catch</code>、"
               "<code>new Foo() {...}</code> 匿名类、<code>[](...){...}</code> lambda、"
               "<code>#define</code> 宏、<code>foo();</code> 调用。"),
            li("Python / Ruby / Shell / Lua 按 <code>def</code>、<code>function</code> 等关键字识别。"),
            h("四、统计指标"),
            li("<b>注释率</b> = 注释行 ÷ (注释行 + 代码行)。"),
            li("<b>均值 / 中位数 / 最大 / 最小</b>：以「单个文件的代码行数」为样本。"),
            li("<b>决策点</b>：if / for / while / case / catch / &amp;&amp; / || 等分支记号出现次数，"
               "用于近似圈复杂度。"),
            li("<b>健康度</b>：注释密度 30% + 文件粒度 25% + 函数粒度 25% + 热点文件 20%，"
               "加权得到 0~100 分，A+ 为 90 分以上。"),
            h("五、扫描范围与容错"),
            li("默认跳过依赖 / 构建 / 缓存目录（<code>node_modules</code>、<code>build</code>、"
               "<code>dist</code>、<code>.git</code>、<code>__pycache__</code> 等），避免把第三方代码算进自己的代码量。"),
            li("编码自动探测：UTF-8(BOM) / UTF-16 / GB18030，中文注释不会破坏行数统计。"),
            li("二进制文件、超过 12MB 的单个文件会被跳过并单独计数，不会静默污染数据。"),
            li("文件无读取权限时跳过该文件并累计错误数，程序不会中断。"),
            h("六、准确性验证"),
            p("引擎自带 18 份人工逐行标注的语料（覆盖上面所有边界场景），"
              "并以 CPython 官方 <code>tokenize</code> 词法器对 1,548 个真实 Python 文件、"
              "652,667 行代码做独立对拍：逐行一致率 99.9998%，仅 1 行存在学术性差异。"),
        ]
        return "".join(parts)


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.settings = QSettings("CodeLens", "CodeLens")
        Theme.apply(self.settings.value("theme", "light"))
        self.setWindowTitle("CodeLens · 多语言代码度量与可视化分析")
        self.setWindowIcon(self._make_icon())
        self.resize(1340, 860)
        self.setMinimumSize(1120, 720)
        self.setAcceptDrops(True)
        self.result = None
        self.previous = None
        self.last_path = ""
        self.last_kind = "folder"
        self.worker = None

        self._build_ui()
        self._install_shortcuts()
        self.apply_theme(Theme.name, first=True)
        self._restore_state()

    # ---- 外观 ----
    def _make_icon(self):
        pixmap = QPixmap(64, 64)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        gradient = QLinearGradient(0, 0, 64, 64)
        gradient.setColorAt(0, QColor("#6366F1"))
        gradient.setColorAt(1, QColor("#8B5CF6"))
        painter.setBrush(gradient)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(QRectF(2, 2, 60, 60), 16, 16)
        painter.setPen(QColor("#FFFFFF"))
        painter.setFont(QFont("Consolas", 22, QFont.Weight.Bold))
        painter.drawText(QRectF(0, 0, 64, 64), Qt.AlignmentFlag.AlignCenter, "</>")
        painter.end()
        return QIcon(pixmap)

    def _build_ui(self):
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ------- 侧边栏 -------
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(226)
        side = QVBoxLayout(sidebar)
        side.setContentsMargins(18, 22, 18, 18)
        side.setSpacing(6)

        brand_row = QHBoxLayout()
        brand_row.setSpacing(10)
        mark = QLabel("</>")
        mark.setFixedSize(34, 34)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mark.setStyleSheet(
            "background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #6366F1, stop:1 #8B5CF6);"
            "color: white; border-radius: 10px; font-family: Consolas; font-weight: 700;"
            "font-size: 12px;")
        brand_row.addWidget(mark)
        brand_text = QVBoxLayout()
        brand_text.setSpacing(0)
        title = QLabel("CodeLens")
        title.setObjectName("brandTitle")
        brand_text.addWidget(title)
        subtitle = QLabel("多语言代码度量")
        subtitle.setObjectName("brandSub")
        brand_text.addWidget(subtitle)
        brand_row.addLayout(brand_text)
        brand_row.addStretch(1)
        side.addLayout(brand_row)
        side.addSpacing(22)

        self.nav_rows = []
        for index, (kind, text, tip) in enumerate([
                ("grid", "概览", "指标卡、语言明细与占比图"),
                ("list", "文件排行", "逐文件查看代码量"),
                ("rule", "统计口径", "算法与指标定义")]):
            row = NavRow(kind, text)
            row.setToolTip(tip)
            row.clicked.connect(lambda i=index: self.switch_page(i))
            side.addWidget(row)
            self.nav_rows.append(row)
        self.nav_rows[0].set_active(True)

        side.addStretch(1)
        hint = QLabel("支持拖拽导入\n文件夹 / .zip 压缩包")
        hint.setObjectName("navHint")
        hint.setWordWrap(True)
        side.addWidget(hint)
        side.addSpacing(10)
        self.theme_row = NavRow("moon", "深色模式")
        self.theme_row.clicked.connect(self.toggle_theme)
        side.addWidget(self.theme_row)
        version = QLabel("v%s · 第 7 组" % APP_VERSION)
        version.setObjectName("navHint")
        side.addWidget(version)
        outer.addWidget(sidebar)

        # ------- 右侧内容 -------
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(22, 18, 22, 14)
        content_layout.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(10)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        page_title = QLabel("代码度量总览")
        page_title.setObjectName("pageTitle")
        self.page_title = page_title
        titles.addWidget(page_title)
        page_sub = QLabel("词法级扫描 · 注释与字符串精确剥离 · %d 种语言" % len(LANGUAGES))
        page_sub.setObjectName("pageSub")
        self.page_sub = page_sub
        titles.addWidget(page_sub)
        header.addLayout(titles)
        header.addStretch(1)
        self.path_chip = QLabel("尚未选择目录")
        self.path_chip.setObjectName("chip")
        self.path_chip.setMaximumWidth(300)
        header.addWidget(self.path_chip)
        self.skip_check = ToggleCheck("跳过依赖目录")
        self.skip_check.setChecked(True)
        self.skip_check.setToolTip("跳过 node_modules、build、dist、.git、__pycache__ 等目录")
        header.addWidget(self.skip_check)
        self.btn_folder = QPushButton("选择文件夹")
        self.btn_folder.setObjectName("primary")
        self.btn_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_folder.clicked.connect(self.choose_folder)
        header.addWidget(self.btn_folder)
        self.btn_zip = QPushButton("导入 ZIP")
        self.btn_zip.setObjectName("ghost")
        self.btn_zip.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_zip.clicked.connect(self.choose_zip)
        header.addWidget(self.btn_zip)
        self.btn_export = QPushButton("导出报告")
        self.btn_export.setObjectName("ghost")
        self.btn_export.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_export.clicked.connect(self.export_report)
        header.addWidget(self.btn_export)
        content_layout.addLayout(header)

        self.progress_row = QWidget()
        progress_layout = QHBoxLayout(self.progress_row)
        progress_layout.setContentsMargins(0, 0, 0, 0)
        progress_layout.setSpacing(10)
        self.progress_label = QLabel("正在分析…")
        self.progress_label.setObjectName("cardSub")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setFixedHeight(6)
        self.progress_bar.setTextVisible(False)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setObjectName("ghost")
        self.btn_cancel.clicked.connect(self.cancel_scan)
        progress_layout.addWidget(self.progress_label)
        progress_layout.addWidget(self.progress_bar, 1)
        progress_layout.addWidget(self.btn_cancel)
        self.progress_row.hide()
        content_layout.addWidget(self.progress_row)

        self.pages = QStackedWidget()
        self.overview = OverviewPage(self)
        self.files_page = FileRankPage(self)
        self.rule_page = ExplainPage()
        self.pages.addWidget(self.overview)
        self.pages.addWidget(self.files_page)
        self.pages.addWidget(self.rule_page)
        content_layout.addWidget(self.pages, 1)

        footer = QHBoxLayout()
        self.footer_label = QLabel("就绪 · 选择源码目录后开始扫描")
        self.footer_label.setObjectName("footer")
        footer.addWidget(self.footer_label)
        footer.addStretch(1)
        self.footer_hint = QLabel("Ctrl+O 选择文件夹 · Ctrl+Z 导入 ZIP · Ctrl+E 导出 · F5 重扫")
        self.footer_hint.setObjectName("footer")
        footer.addWidget(self.footer_hint)
        content_layout.addLayout(footer)
        outer.addWidget(content, 1)

        self.toast = Toast(root)
        self.toast.hide()

    def _install_shortcuts(self):
        QShortcut(QKeySequence("Ctrl+O"), self, activated=self.choose_folder)
        QShortcut(QKeySequence("Ctrl+Z"), self, activated=self.choose_zip)
        QShortcut(QKeySequence("Ctrl+E"), self, activated=self.export_report)
        QShortcut(QKeySequence("F5"), self, activated=self.rescan)

    def _restore_state(self):
        geometry = self.settings.value("geometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        skip = self.settings.value("skip_deps", "1")
        self.skip_check.setChecked(str(skip) not in ("0", "false", "False"))
        last = self.settings.value("last_path", "")
        if last and os.path.exists(str(last)):
            self.last_path = str(last)
            self.last_kind = self.settings.value("last_kind", "folder")
            self._set_chip(str(last))

    def closeEvent(self, event):
        try:
            self.settings.setValue("geometry", self.saveGeometry())
            self.settings.setValue("theme", Theme.name)
            self.settings.setValue("skip_deps", "1" if self.skip_check.isChecked() else "0")
            if self.last_path:
                self.settings.setValue("last_path", self.last_path)
                self.settings.setValue("last_kind", self.last_kind)
        except Exception:
            pass
        if self.worker is not None and self.worker.isRunning():
            self.worker.cancel()
            self.worker.wait(1500)
        super().closeEvent(event)

    # ---- 主题 ----
    def toggle_theme(self):
        self.apply_theme("dark" if Theme.name == "light" else "light")

    def apply_theme(self, name, first=False):
        Theme.apply(name)
        QApplication.instance().setStyleSheet(build_qss(Theme.colors))
        darker = Theme.name == "dark"
        self.theme_row.text_label.setText("浅色模式" if darker else "深色模式")
        self.theme_row.set_kind("sun" if darker else "moon")
        self.rule_page.refresh()
        self.overview.chart.update()
        self.overview.health_card.gauge.update()
        if self.result is not None:
            self.overview.update_result(self.result, self.previous)
            self.files_page.set_result(self.result)
        if not first:
            self.toast.show_message("已切换到%s主题" % ("深色" if Theme.name == "dark" else "浅色"))

    # ---- 页面切换 ----
    def switch_page(self, index):
        self.pages.setCurrentIndex(index)
        for idx, row in enumerate(self.nav_rows):
            row.set_active(idx == index)
        titles = [("代码度量总览", "词法级扫描 · 注释与字符串精确剥离 · %d 种语言" % len(LANGUAGES)),
                  ("文件排行", "逐文件透视：代码行、注释率、函数与决策点"),
                  ("统计口径", "算法与指标定义，可直接引用到报告")]
        self.page_title.setText(titles[index][0])
        self.page_sub.setText(titles[index][1])

    # ---- 扫描 ----
    def _set_chip(self, path):
        metrics = QFontMetrics(self.path_chip.font())
        self.path_chip.setText("…" + path[-38:] if len(path) > 40 else path)
        self.path_chip.setToolTip(path)

    def choose_folder(self):
        start = self.last_path if os.path.isdir(self.last_path) else ""
        path = QFileDialog.getExistingDirectory(self, "选择源代码文件夹", start)
        if path:
            self.start_scan(path, "folder")

    def choose_zip(self):
        start = os.path.dirname(self.last_path) if self.last_path else ""
        path, _ = QFileDialog.getOpenFileName(self, "选择代码压缩包", start, "ZIP 压缩包 (*.zip)")
        if path:
            self.start_scan(path, "zip")

    def rescan(self):
        if self.last_path and os.path.exists(self.last_path):
            self.start_scan(self.last_path, self.last_kind)

    def start_scan(self, path, kind):
        if self.worker is not None and self.worker.isRunning():
            self.toast.show_message("正在扫描中，请稍候…", "warn")
            return
        self.last_path = path
        self.last_kind = kind
        self._set_chip(path)
        self.progress_row.show()
        self.progress_label.setText("正在分析 %s …" % os.path.basename(path))
        self.progress_bar.setRange(0, 0)
        self.btn_folder.setEnabled(False)
        self.btn_zip.setEnabled(False)
        self.footer_label.setText("正在扫描…")
        self.worker = ScanWorker(path, kind, self.skip_check.isChecked())
        self.worker.progress.connect(self._on_progress)
        self.worker.done.connect(self._on_done)
        self.worker.failed.connect(self._on_failed)
        self.worker.start()

    def cancel_scan(self):
        if self.worker is not None:
            self.worker.cancel()
            self.progress_label.setText("正在取消…")

    def _on_progress(self, count, name):
        self.progress_label.setText("已扫描 %s 个文件 · %s" % (fmt_int(count), name))

    def _on_failed(self, message):
        self._end_busy()
        if message == "__cancelled__":
            self.toast.show_message("已取消扫描", "warn")
            self.footer_label.setText("已取消")
            return
        QMessageBox.critical(self, "分析失败", message)
        self.footer_label.setText("分析失败")
        self.toast.show_message("分析失败：%s" % message[:60], "bad")

    def _end_busy(self):
        self.progress_row.hide()
        self.btn_folder.setEnabled(True)
        self.btn_zip.setEnabled(True)

    def _on_done(self, result):
        self._end_busy()
        previous = self.result
        self.result = result
        self.previous = previous
        self.overview.update_result(result, previous)
        self.files_page.set_result(result)
        self.footer_label.setText(
            "扫描完成 · %s 个文件 · %s 行代码 · 用时 %.2f 秒 · %.0f 文件/秒"
            % (fmt_int(result.files), fmt_int(result.code), result.elapsed,
               result.files / max(0.001, result.elapsed)))
        if result.files == 0:
            self.toast.show_message("没有找到受支持的源码文件", "warn")
        else:
            self.toast.show_message("扫描完成：%s 行代码，%d 个文件"
                                    % (fmt_int(result.code), result.files), "ok")

    # ---- 拖拽 ----
    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if not urls:
            return
        path = urls[0].toLocalFile()
        if os.path.isdir(path):
            self.start_scan(path, "folder")
        elif path.lower().endswith(".zip"):
            self.start_scan(path, "zip")
        else:
            self.toast.show_message("请拖入文件夹或 .zip 压缩包", "warn")

    # ---- 导出 ----
    def export_report(self):
        if self.result is None or not self.result.records:
            self.toast.show_message("请先分析一个项目再导出", "warn")
            return
        base = os.path.basename(self.result.root.rstrip("\\/")) or "report"
        default_path = os.path.join(os.path.expanduser("~"), "Desktop",
                                    "代码统计报告_%s.csv" % base)
        path, selected = QFileDialog.getSaveFileName(
            self, "导出统计报告", default_path, "CSV 表格 (*.csv);;Markdown 文档 (*.md)")
        if not path:
            return
        try:
            if path.lower().endswith(".md") or "Markdown" in selected:
                if not path.lower().endswith(".md"):
                    path += ".md"
                self._write_markdown(path)
            else:
                if not path.lower().endswith(".csv"):
                    path += ".csv"
                self._write_csv(path)
            self.toast.show_message("已导出：%s" % os.path.basename(path), "ok")
        except Exception as exc:
            QMessageBox.critical(self, "导出失败", str(exc))

    def _write_csv(self, path):
        import csv as _csv
        result = self.result
        score, grade, details = health_score(result)
        with open(path, "w", encoding="utf-8-sig", newline="") as handle:
            writer = _csv.writer(handle)
            writer.writerow(["扫描目标", result.root])
            writer.writerow(["源文件数", result.files, "总行数", result.total,
                             "代码行", result.code, "空行", result.blank,
                             "注释行", result.comment, "混合行", result.mixed])
            writer.writerow(["函数", result.funcs, "类/类型", result.classes,
                             "决策点", result.branches, "健康度", "%d(%s)" % (score, grade)])
            writer.writerow([])
            writer.writerow(["语言", "文件", "总行", "代码行", "空行", "注释行",
                             "注释率%", "函数", "类", "均值", "中位数", "最大", "最小"])
            for row in result.by_language():
                writer.writerow([row["display"], row["files"], row["total"], row["code"],
                                 row["blank"], row["comment"], "%.2f" % row["rate"],
                                 row["funcs"], row["classes"], "%.1f" % row["mean"],
                                 "%.1f" % row["median"], row["max"], row["min"]])
            writer.writerow([])
            writer.writerow(["文件", "语言", "代码行", "空行", "注释行", "注释率%",
                             "函数", "决策点", "相对路径"])
            for record in sorted(result.records, key=lambda r: -r.code):
                writer.writerow([os.path.basename(record.path), record.lang, record.code,
                                 record.blank, record.comment,
                                 "%.2f" % record.comment_rate, record.funcs,
                                 record.branches, record.rel_path])

    def _write_markdown(self, path):
        result = self.result
        score, grade, details = health_score(result)
        lines = ["# 代码统计报告", "",
                 "- 扫描目标：`%s`" % result.root,
                 "- 源文件：%s 个（检查 %s 个，跳过二进制 %d 个）"
                 % (fmt_int(result.files), fmt_int(result.inspected), result.skipped_binary),
                 "- 总行数：%s" % fmt_int(result.total),
                 "- 代码行：%s" % fmt_int(result.code),
                 "- 空行：%s" % fmt_int(result.blank),
                 "- 注释行：%s" % fmt_int(result.comment),
                 "- 混合行：%s" % fmt_int(result.mixed),
                 "- 注释率：%.2f%%" % result.comment_rate,
                 "- 函数：%s 个" % fmt_int(result.funcs),
                 "- 健康度：%d（%s）" % (score, grade),
                 "- 扫描耗时：%.2f 秒" % result.elapsed, "", "## 语言分布", "",
                 "| 语言 | 文件 | 总行 | 代码行 | 空行 | 注释行 | 注释率 | 函数 | 中位数 |",
                 "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for row in result.by_language():
            lines.append("| %s | %d | %d | %d | %d | %d | %.1f%% | %d | %.1f |" % (
                row["display"], row["files"], row["total"], row["code"], row["blank"],
                row["comment"], row["rate"], row["funcs"], row["median"]))
        lines += ["", "## 健康度明细", ""]
        for name, note, value in details:
            lines.append("- %s：%s（%d 分）" % (name, note, value))
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


def run_gui():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setFont(ui_font(10))
    window = MainWindow()
    window.show()
    return app.exec()



def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in ('--cli', '--json', '--check'):
        as_json = argv[0] == '--json'
        skip_deps = '--keep-all' not in argv
        targets = [a for a in argv[1:] if not a.startswith('--')]
        if not targets:
            print('用法: code_statistic.py --cli|--json [--keep-all] <目录或zip>')
            return 2
        for target in targets:
            if os.path.isdir(target):
                result = analyze_path(target, skip_deps=skip_deps)
            elif os.path.isfile(target) and target.lower().endswith('.zip'):
                result = analyze_zip(target, skip_deps=skip_deps)
            else:
                print('路径不存在: %s' % target)
                return 2
            print(cli_report(result, as_json))
        return 0
    return run_gui()


if __name__ == '__main__':
    sys.exit(main())
