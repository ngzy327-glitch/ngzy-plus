"""XCQB per-account callback questions. No shared answer cache or guessed callbacks."""
import ast
from dataclasses import dataclass
from fractions import Fraction
import operator
import re
import unicodedata


@dataclass(frozen=True)
class Quiz:
    question: str
    options: dict[str, str]


def normalize(text):
    return unicodedata.normalize('NFKC', text or '').replace('\u200b','').strip()


def is_quiz_prompt(text):
    return bool(re.search(r'本人验[证證]题|本人驗證題|记住答案字母|記住答案字母', normalize(text)))


def parse_quiz(text):
    text = normalize(text)
    if not is_quiz_prompt(text):
        return None
    text = re.split(r'记住答案|記住答案|关闭后|關閉後|答对后|答對後',text)[0]
    pattern = re.compile(r'(?<![A-Za-z0-9])([ABCD])\s*[:：.、)]\s*')
    matches = list(pattern.finditer(text))
    if [m[1] for m in matches] != list('ABCD'):
        return None
    options = {}
    for i,m in enumerate(matches):
        value = text[m.end():matches[i+1].start() if i<3 else len(text)].strip()
        if not value or len(value)>300:
            return None
        options[m[1]]=value
    question = re.sub(r'^.*?(?:本人验证题|本人驗證題)\s*[:：]?\s*','',text[:matches[0].start()],flags=re.S).strip()
    return Quiz(question,options) if question and len(question)<=1000 else None


def arithmetic_choice(quiz):
    expression = normalize(quiz.question).replace('×','*').replace('÷','/').replace('−','-')
    expression = re.sub(r'\s*=\s*[?？]?\s*$','',expression).strip()
    if not re.fullmatch(r'[\d\s.+*/%()\-]{1,100}',expression):
        return None
    try:
        tree=ast.parse(expression,mode='eval')
        if len(list(ast.walk(tree)))>40:return None
        def visit(node):
            if isinstance(node,ast.Constant) and type(node.value) in (int,float):
                value=Fraction(str(node.value))
            elif isinstance(node,ast.UnaryOp) and isinstance(node.op,(ast.UAdd,ast.USub)):
                value=visit(node.operand)*(1 if isinstance(node.op,ast.UAdd) else -1)
            elif isinstance(node,ast.BinOp) and type(node.op) in (ast.Add,ast.Sub,ast.Mult,ast.Div,ast.FloorDiv,ast.Mod):
                operation={ast.Add:operator.add,ast.Sub:operator.sub,ast.Mult:operator.mul,
                    ast.Div:operator.truediv,ast.FloorDiv:operator.floordiv,ast.Mod:operator.mod}[type(node.op)]
                value=operation(visit(node.left),visit(node.right))
            else:raise ValueError()
            if abs(value)>10**12:raise ValueError()
            return value
        answer=visit(tree.body)
        choices=[label for label,value in quiz.options.items() if Fraction(value.strip())==answer]
        return choices[0] if len(choices)==1 else None
    except (ValueError,SyntaxError,ZeroDivisionError,OverflowError):
        return None


def button_choice(label):
    label=normalize(label).upper().replace('🅰','A').replace('🅱','B').replace('\ufe0f','')
    m=re.fullmatch(r'(?:选|選|选择|選擇|答案)?\s*[\[(]?([ABCD])[\])]?(?:\s*[:.、-]\s*[^\n]+)?',label)
    return m[1] if m else None
