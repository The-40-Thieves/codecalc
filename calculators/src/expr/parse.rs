//! Python's expression grammar, down to a flat program in evaluation order.
//!
//! A construct Python parses but `calc_exact` refuses becomes a [`Op::Fail`]
//! where the refusal happens. It is placed before the operands when Python
//! refuses without evaluating them, so `foo(1/0)` reports the function and not
//! the division.

use num_bigint::BigInt;

use super::funcs;
use super::screen::literal_int;
use super::token::{Kind as Tok, Token, Tokens};
use crate::errors::Refusal;
use crate::pyfmt;
use crate::ratio::Ratio;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Bin {
    Add,
    Sub,
    Mul,
    Div,
    FloorDiv,
    Mod,
    Pow,
    And,
    Or,
    Xor,
    Shl,
    Shr,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Cmp {
    Gt,
    Ge,
    Lt,
    Le,
    Eq,
    Ne,
}

#[derive(Clone, Debug)]
pub(crate) enum Op {
    Num(Ratio),
    /// `pi`, `e` or `tau`: the name and the double that stands for it.
    Const(&'static str, f64),
    Plus,
    Neg,
    Invert,
    Bin(Bin),
    Cmp(Cmp),
    /// A function and how many arguments are on the stack for it.
    Call(&'static str, usize),
    Fail(Refusal),
}

const CONSTS: &[(&str, f64)] = &[
    ("pi", std::f64::consts::PI),
    ("e", std::f64::consts::E),
    ("tau", std::f64::consts::TAU),
];

const INVALID: &str = "invalid syntax";

/// What the parser needs to know about an operand it has just emitted.
enum Node {
    /// A bare name, which a call can use as its function.
    Name(String),
    Other,
}

struct Parser<'a> {
    tokens: &'a [Token],
    pos: usize,
    ops: Vec<Op>,
}

type Parsed<T> = Result<T, String>;

/// Parses a whole expression.
pub(crate) fn parse(tokens: &Tokens) -> Parsed<Vec<Op>> {
    if tokens.indented {
        return Err("unexpected indent".into());
    }
    let mut p = Parser {
        tokens: &tokens.list,
        pos: 0,
        ops: Vec::new(),
    };
    p.expression()?;
    if p.eat(",") {
        while !matches!(p.peek(), Tok::Newline | Tok::End) {
            p.expression()?;
            if !p.eat(",") {
                break;
            }
        }
        p.refuse_at(0, "unsupported syntax: Tuple");
    }
    while *p.peek() == Tok::Newline {
        p.pos += 1;
    }
    match p.peek() {
        Tok::End => Ok(p.ops),
        _ => Err(p.unexpected()),
    }
}

impl Parser<'_> {
    fn peek(&self) -> &Tok {
        self.tokens.get(self.pos).map_or(&Tok::End, |t| &t.kind)
    }

    fn eat(&mut self, op: &str) -> bool {
        let found = matches!(self.peek(), Tok::Op(o) if *o == op);
        self.pos += usize::from(found);
        found
    }

    fn eat_name(&mut self, word: &str) -> bool {
        let found = matches!(self.peek(), Tok::Name(n) if n == word);
        self.pos += usize::from(found);
        found
    }

    /// Python's message for the token that cannot go here, for the cases a
    /// person is likely to meet.
    fn unexpected(&self) -> String {
        let Some(tok) = self.tokens.get(self.pos) else {
            return INVALID.into();
        };
        let after_number = self
            .pos
            .checked_sub(1)
            .and_then(|i| self.tokens.get(i))
            .is_some_and(|t| matches!(t.kind, Tok::Number(_)));
        match &tok.kind {
            Tok::Name(_) if tok.glued && after_number => "invalid decimal literal".into(),
            Tok::Op(")") => "unmatched ')'".into(),
            Tok::Op("<>") => "invalid syntax.  Maybe you meant '!=' instead of '<>'?".into(),
            Tok::Unknown(c) if !c.is_ascii() => {
                format!("invalid character '{c}' (U+{:04X})", *c as u32)
            }
            _ => INVALID.into(),
        }
    }

    /// Makes everything emitted since `start` unreachable behind a refusal.
    fn refuse_at(&mut self, start: usize, message: impl Into<String>) {
        self.ops.truncate(start);
        self.ops.push(Op::Fail(Refusal::validation(message)));
    }

    fn expression(&mut self) -> Parsed<Node> {
        self.chain("or", |p| p.chain("and", Self::inversion))
    }

    /// `x or y or z` and `x and y`, which parse and are then refused.
    fn chain(&mut self, word: &str, next: impl Fn(&mut Self) -> Parsed<Node>) -> Parsed<Node> {
        let start = self.ops.len();
        let mut node = next(self)?;
        while self.eat_name(word) {
            next(self)?;
            self.refuse_at(start, "unsupported syntax: BoolOp");
            node = Node::Other;
        }
        Ok(node)
    }

    fn inversion(&mut self) -> Parsed<Node> {
        let start = self.ops.len();
        let mut inverted = false;
        while self.eat_name("not") {
            inverted = true;
        }
        let node = self.comparison()?;
        if !inverted {
            return Ok(node);
        }
        self.refuse_at(start, "unsupported unary op");
        Ok(Node::Other)
    }

    fn comparison(&mut self) -> Parsed<Node> {
        let start = self.ops.len();
        let mut node = self.binary(0)?;
        let mut count = 0;
        loop {
            let cmp = match self.peek() {
                Tok::Op(">") => Cmp::Gt,
                Tok::Op(">=") => Cmp::Ge,
                Tok::Op("<") => Cmp::Lt,
                Tok::Op("<=") => Cmp::Le,
                Tok::Op("==") => Cmp::Eq,
                Tok::Op("!=") => Cmp::Ne,
                _ => return Ok(node),
            };
            self.pos += 1;
            self.binary(0)?;
            self.ops.push(Op::Cmp(cmp));
            node = Node::Other;
            count += 1;
            if count > 1 {
                self.refuse_at(start, "chained comparisons not supported");
            }
        }
    }

    /// The left-associative operators, by precedence climbing. One stack frame
    /// per parenthesis instead of one per level keeps 200 nested parentheses
    /// inside a browser's 1 MB of WebAssembly stack.
    fn binary(&mut self, loosest: u8) -> Parsed<Node> {
        let mut node = self.factor()?;
        loop {
            let (level, bin) = match self.peek() {
                Tok::Op("|") => (0, Bin::Or),
                Tok::Op("^") => (1, Bin::Xor),
                Tok::Op("&") => (2, Bin::And),
                Tok::Op("<<") => (3, Bin::Shl),
                Tok::Op(">>") => (3, Bin::Shr),
                Tok::Op("+") => (4, Bin::Add),
                Tok::Op("-") => (4, Bin::Sub),
                Tok::Op("*") => (5, Bin::Mul),
                Tok::Op("/") => (5, Bin::Div),
                Tok::Op("//") => (5, Bin::FloorDiv),
                Tok::Op("%") => (5, Bin::Mod),
                _ => return Ok(node),
            };
            if level < loosest {
                return Ok(node);
            }
            self.pos += 1;
            self.binary(level + 1)?;
            self.ops.push(Op::Bin(bin));
            node = Node::Other;
        }
    }

    /// Signs, then a power. `-2**2` is `-(2**2)` and `2**-1` is allowed.
    fn factor(&mut self) -> Parsed<Node> {
        let mut signs = Vec::new();
        loop {
            signs.push(match self.peek() {
                Tok::Op("+") => Op::Plus,
                Tok::Op("-") => Op::Neg,
                Tok::Op("~") => Op::Invert,
                _ => break,
            });
            self.pos += 1;
        }
        let mut node = self.primary()?;
        if self.eat("**") {
            self.factor()?;
            self.ops.push(Op::Bin(Bin::Pow));
            node = Node::Other;
        }
        if signs.is_empty() {
            return Ok(node);
        }
        self.ops.extend(signs.into_iter().rev());
        Ok(Node::Other)
    }

    fn primary(&mut self) -> Parsed<Node> {
        let start = self.ops.len();
        let mut node = self.atom()?;
        while self.eat("(") {
            let func = match &node {
                Node::Name(name) => funcs::find(name),
                Node::Other => None,
            };
            if func.is_some() {
                self.ops.truncate(start); // the name is not a value here
            }
            let count = self.arguments()?;
            match func {
                Some(name) => self.ops.push(Op::Call(name, count)),
                None => self.refuse_at(start, "only whitelisted math functions are callable"),
            }
            node = Node::Other;
        }
        Ok(node)
    }

    /// Call arguments after the `(`. Returns how many are left on the stack.
    fn arguments(&mut self) -> Parsed<usize> {
        let mut count = 0;
        let mut unpacked = false;
        while !self.eat(")") {
            let start = self.ops.len();
            if self.eat("**") {
                // PARITY: Python's evaluator never looks at keyword arguments,
                // so `abs(-1, **2)` is 1 there and here.
                self.expression()?;
                self.ops.truncate(start);
                unpacked = true;
            } else if self.eat("*") {
                if unpacked {
                    return Err(
                        "iterable argument unpacking follows keyword argument unpacking".into(),
                    );
                }
                self.expression()?;
                self.refuse_at(start, "unsupported syntax: Starred");
                count += 1;
            } else {
                self.expression()?;
                if unpacked {
                    return Err("positional argument follows keyword argument unpacking".into());
                }
                count += 1;
            }
            if !self.eat(",") && !matches!(self.peek(), Tok::Op(")")) {
                return Err(match self.unexpected() {
                    m if m == INVALID => "invalid syntax. Perhaps you forgot a comma?".into(),
                    m => m,
                });
            }
        }
        Ok(count)
    }

    fn atom(&mut self) -> Parsed<Node> {
        match self.peek().clone() {
            Tok::Number(text) => {
                self.pos += 1;
                let op = number(&text)?;
                self.ops.push(op);
                Ok(Node::Other)
            }
            Tok::Name(name) => {
                if matches!(name.as_str(), "and" | "or" | "not") {
                    return Err(self.unexpected());
                }
                self.pos += 1;
                if matches!(name.as_str(), "True" | "False" | "None") {
                    self.refuse(format!("unsupported literal {name}"));
                    return Ok(Node::Other);
                }
                match CONSTS.iter().find(|(n, _)| *n == name) {
                    Some((n, x)) => self.ops.push(Op::Const(n, *x)),
                    None => self.refuse(format!("unknown name {}", pyfmt::str_repr(&name))),
                }
                Ok(Node::Name(name))
            }
            Tok::Op("(") => {
                self.pos += 1;
                self.group()
            }
            _ => Err(self.unexpected()),
        }
    }

    fn refuse(&mut self, message: String) {
        self.ops.push(Op::Fail(Refusal::validation(message)));
    }

    /// `(x)` is `x`. `()`, `(x,)` and `(*x, y)` are tuples.
    fn group(&mut self) -> Parsed<Node> {
        let start = self.ops.len();
        let mut tuple = self.eat(")");
        if tuple {
            self.refuse_at(start, "unsupported syntax: Tuple");
            return Ok(Node::Other);
        }
        let mut starred = false;
        let mut node;
        loop {
            if self.eat("*") {
                starred = true;
                node = self.binary(0)?;
            } else {
                node = self.expression()?;
            }
            if self.eat(")") {
                break;
            }
            if !self.eat(",") {
                return Err(match self.unexpected() {
                    m if m == INVALID => "invalid syntax. Perhaps you forgot a comma?".into(),
                    m => m,
                });
            }
            tuple = true;
            if self.eat(")") {
                break;
            }
        }
        if tuple {
            self.refuse_at(start, "unsupported syntax: Tuple");
            return Ok(Node::Other);
        }
        if starred {
            return Err("cannot use starred expression here".into());
        }
        Ok(node)
    }
}

/// A numeric literal. A decimal one is read from its digits, never through a
/// double, so `0.1` is exactly a tenth.
fn number(text: &str) -> Parsed<Op> {
    let clean = text.replace('_', "");
    let based = matches!(
        clean.get(..2),
        Some("0x" | "0X" | "0o" | "0O" | "0b" | "0B")
    );
    if !based {
        if let Some(digits) = clean.strip_suffix(['j', 'J']) {
            let x: f64 = digits.parse().map_err(|_| INVALID)?;
            let shown = pyfmt::float_repr(x);
            let shown = shown.strip_suffix(".0").unwrap_or(&shown);
            return Ok(Op::Fail(Refusal::validation(format!(
                "unsupported literal {shown}j"
            ))));
        }
        if clean.contains(['.', 'e', 'E']) {
            return match Ratio::parse(&clean) {
                Ok(Some(r)) => Ok(Op::Num(r)),
                Ok(None) => Err(INVALID.into()),
                Err(refusal) => Ok(Op::Fail(refusal)),
            };
        }
    }
    match literal_int(&clean) {
        Some(n) => Ok(Op::Num(Ratio::int(BigInt::from(n)))),
        None => Err(
            "leading zeros in decimal integer literals are not permitted; use an 0o prefix for \
             octal integers"
                .into(),
        ),
    }
}
