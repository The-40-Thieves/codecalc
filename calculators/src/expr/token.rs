//! Python's tokenizer, as far as an arithmetic expression can reach it.
//!
//! The split between the two kinds of failure is Python's. A malformed number
//! such as `1__0` fails here, before the screen in [`super::screen`] has looked
//! at anything; `1abc` is two tokens that the parser then refuses.

/// What a token is.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum Kind {
    Number(String),
    Name(String),
    Str,
    Op(&'static str),
    /// A character with no meaning here. The parser reports it.
    Unknown(char),
    Newline,
    End,
}

/// A token, and whether it touches the one before it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Token {
    pub kind: Kind,
    pub glued: bool,
}

/// The tokens of an expression.
#[derive(Debug)]
pub(crate) struct Tokens {
    pub list: Vec<Token>,
    /// The first line with anything on it starts with whitespace, which Python
    /// calls an unexpected indent.
    pub indented: bool,
}

/// CPython's `MAXLEVEL`.
const MAX_NESTING: usize = 200;

/// Longest first, so that `**=` is not read as `**` and `=`.
const OPS: &[&str] = &[
    "**=", "//=", ">>=", "<<=", "...", "!=", "->", ":=", "**", "*=", "//", "/=", "%=", "@=", "==",
    "<=", ">=", "<>", "<<", ">>", "+=", "-=", "&=", "|=", "^=", "+", "-", "*", "/", "%", "&", "|",
    "^", "~", "<", ">", "(", ")", "[", "]", "{", "}", ",", ":", ".", ";", "@", "=", "!",
];

const STRING_PREFIXES: &[&str] = &["r", "u", "b", "f", "br", "rb", "fr", "rf"];

struct Scanner {
    /// The text with every line ending written as `\n`.
    text: Vec<char>,
    pos: usize,
}

impl Scanner {
    fn peek(&self) -> Option<char> {
        self.text.get(self.pos).copied()
    }

    fn at(&self, i: usize) -> Option<char> {
        self.text.get(i).copied()
    }

    fn digit(&self) -> bool {
        self.peek().is_some_and(|c| c.is_ascii_digit())
    }

    fn eat(&mut self, wanted: &[char]) -> bool {
        let found = self.peek().is_some_and(|c| wanted.contains(&c));
        self.pos += usize::from(found);
        found
    }

    /// Digits with single underscores between them, after a first digit.
    fn decimal_tail(&mut self) -> Result<(), String> {
        loop {
            while self.digit() {
                self.pos += 1;
            }
            if !self.eat(&['_']) {
                return Ok(());
            }
            if !self.digit() {
                return Err("invalid decimal literal".into());
            }
        }
    }

    /// Digits after `0x`, `0o` or `0b`.
    fn based(&mut self, name: &str, radix: u32) -> Result<(), String> {
        loop {
            self.eat(&['_']);
            let start = self.pos;
            while self.peek().is_some_and(|c| c.is_digit(radix)) {
                self.pos += 1;
            }
            if let Some(c) = self.peek().filter(char::is_ascii_digit) {
                return Err(format!("invalid digit '{c}' in {name} literal"));
            }
            if self.pos == start {
                return Err(format!("invalid {name} literal"));
            }
            if self.peek() != Some('_') {
                return Ok(());
            }
        }
    }

    fn number(&mut self) -> Result<(), String> {
        if self.peek() == Some('0') {
            let based = match self.at(self.pos + 1) {
                Some('x' | 'X') => Some(("hexadecimal", 16)),
                Some('o' | 'O') => Some(("octal", 8)),
                Some('b' | 'B') => Some(("binary", 2)),
                _ => None,
            };
            if let Some((name, radix)) = based {
                self.pos += 2;
                return self.based(name, radix);
            }
        }
        if self.digit() {
            self.decimal_tail()?;
        }
        if self.eat(&['.']) && self.digit() {
            self.decimal_tail()?;
        }
        if matches!(self.peek(), Some('e' | 'E')) {
            let mark = self.pos;
            self.pos += 1;
            let signed = self.eat(&['+', '-']);
            if self.digit() {
                self.decimal_tail()?;
            } else if signed {
                return Err("invalid decimal literal".into());
            } else {
                self.pos = mark; // `1e` is the number 1 and the name e
            }
        }
        self.eat(&['j', 'J']);
        Ok(())
    }

    /// A string literal from its opening quote. Only its extent matters: the
    /// screen refuses every string.
    fn string(&mut self) -> Result<(), String> {
        let Some(quote) = self.peek() else {
            return Ok(());
        };
        let triple = self.at(self.pos + 1) == Some(quote) && self.at(self.pos + 2) == Some(quote);
        self.pos += if triple { 3 } else { 1 };
        let mut run = 0;
        while let Some(c) = self.peek() {
            self.pos += 1;
            match c {
                '\\' => {
                    self.pos += 1;
                    run = 0;
                }
                '\n' if !triple => break,
                c if c == quote => {
                    run += 1;
                    if !triple || run == 3 {
                        return Ok(());
                    }
                }
                _ => run = 0,
            }
        }
        Err(if triple {
            "EOF in multi-line string".into()
        } else {
            "unterminated string literal".into()
        })
    }
}

fn starts_name(c: char) -> bool {
    c == '_' || c.is_ascii_alphabetic() || (!c.is_ascii() && c.is_alphabetic())
}

fn continues_name(c: char) -> bool {
    starts_name(c) || c.is_ascii_digit() || (!c.is_ascii() && c.is_alphanumeric())
}

/// Splits `text` into tokens, or says why Python could not.
pub(crate) fn tokenize(text: &str) -> Result<Tokens, String> {
    let normalized: Vec<char> = text
        .replace("\r\n", "\n")
        .replace('\r', "\n")
        .chars()
        .collect();
    let mut s = Scanner {
        text: normalized,
        pos: 0,
    };
    let mut list: Vec<Token> = Vec::new();
    let mut indented = false;
    let mut depth = 0usize;
    let mut line_start = true;
    let mut glued = false;
    loop {
        if line_start && depth == 0 {
            line_start = false;
            let column = indentation(&mut s)?;
            // Only the first line with a token on it can be indented from zero.
            let blank = matches!(s.peek(), None | Some('\n' | '#'));
            if !blank && list.is_empty() && column > 0 {
                indented = true;
            }
        }
        let Some(c) = s.peek() else { break };
        let start = s.pos;
        let kind = match c {
            ' ' | '\t' | '\u{c}' => {
                s.pos += 1;
                glued = false;
                continue;
            }
            '#' => {
                while s.peek().is_some_and(|c| c != '\n') {
                    s.pos += 1;
                }
                continue;
            }
            '\\' => {
                s.pos += 1;
                match s.peek() {
                    Some('\n') => s.pos += 1,
                    Some(_) => {
                        return Err("unexpected character after line continuation character".into());
                    }
                    None => {}
                }
                if s.peek().is_none() {
                    return Err("unexpected EOF in multi-line statement".into());
                }
                glued = false;
                continue;
            }
            '\n' => {
                s.pos += 1;
                line_start = true;
                glued = false;
                let ends_line = depth == 0 && list.last().is_some_and(|t| t.kind != Kind::Newline);
                if !ends_line {
                    continue;
                }
                Kind::Newline
            }
            '"' | '\'' => {
                s.string()?;
                Kind::Str
            }
            c if c.is_ascii_digit()
                || (c == '.' && s.at(s.pos + 1).is_some_and(|d| d.is_ascii_digit())) =>
            {
                s.number()?;
                Kind::Number(s.text[start..s.pos].iter().collect())
            }
            c if starts_name(c) => {
                while s.peek().is_some_and(continues_name) {
                    s.pos += 1;
                }
                let name: String = s.text[start..s.pos].iter().collect();
                let quoted = matches!(s.peek(), Some('"' | '\''));
                if quoted && STRING_PREFIXES.contains(&name.to_ascii_lowercase().as_str()) {
                    s.string()?;
                    Kind::Str
                } else {
                    Kind::Name(name)
                }
            }
            c => match OPS.iter().find(|op| {
                op.chars()
                    .enumerate()
                    .all(|(i, o)| s.at(s.pos + i) == Some(o))
            }) {
                Some(op) => {
                    s.pos += op.len();
                    match *op {
                        "(" | "[" | "{" => {
                            depth += 1;
                            if depth > MAX_NESTING {
                                return Err("too many nested parentheses".into());
                            }
                        }
                        ")" | "]" | "}" => depth = depth.saturating_sub(1),
                        _ => {}
                    }
                    Kind::Op(op)
                }
                None => {
                    s.pos += 1;
                    Kind::Unknown(c)
                }
            },
        };
        list.push(Token { kind, glued });
        glued = true;
    }
    if depth > 0 {
        return Err("unexpected EOF in multi-line statement".into());
    }
    list.push(Token {
        kind: Kind::End,
        glued: false,
    });
    Ok(Tokens { list, indented })
}

/// The column the next token starts in. A form feed resets it, as in Python.
fn indentation(s: &mut Scanner) -> Result<usize, String> {
    let (mut column, mut continued) = (0, 0);
    while let Some(c) = s.peek() {
        match c {
            ' ' => column += 1,
            '\t' => column = (column / 8 + 1) * 8,
            '\u{c}' => column = 0,
            '\\' if s.at(s.pos + 1) == Some('\n') => {
                if continued == 0 {
                    continued = column;
                }
                s.pos += 1;
            }
            _ => break,
        }
        s.pos += 1;
    }
    Ok(if continued == 0 { column } else { continued })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn kinds(text: &str) -> Vec<Kind> {
        let mut kinds: Vec<Kind> = tokenize(text)
            .unwrap()
            .list
            .into_iter()
            .map(|t| t.kind)
            .collect();
        assert_eq!(kinds.pop(), Some(Kind::End));
        kinds
    }

    fn num(s: &str) -> Kind {
        Kind::Number(s.into())
    }

    fn name(s: &str) -> Kind {
        Kind::Name(s.into())
    }

    #[test]
    fn numbers_end_where_python_ends_them() {
        assert_eq!(kinds("1e5"), [num("1e5")]);
        assert_eq!(kinds("1e"), [num("1"), name("e")]);
        assert_eq!(kinds("1._5"), [num("1."), name("_5")]);
        assert_eq!(kinds("1..2"), [num("1."), num(".2")]);
        assert_eq!(kinds("0xfor"), [num("0xf"), name("or")]);
        assert_eq!(kinds("1_0.0_1e1_0j"), [num("1_0.0_1e1_0j")]);
        for bad in ["1_", "1__0", "1e+", "0x", "0x_", "0b12", "0o8", "0xf_"] {
            assert!(tokenize(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn longest_operator_wins() {
        assert_eq!(
            kinds("2**3//4"),
            [num("2"), Kind::Op("**"), num("3"), Kind::Op("//"), num("4")]
        );
    }

    #[test]
    fn strings_are_one_token() {
        assert_eq!(
            kinds(r#"rb"a\"b" + 1"#),
            [Kind::Str, Kind::Op("+"), num("1")]
        );
        assert_eq!(kinds("'''a\n'b'''"), [Kind::Str]);
        assert!(tokenize("'a\n'").is_err());
        assert!(tokenize("'''a''").is_err());
    }

    #[test]
    fn lines_and_indentation() {
        assert_eq!(
            kinds("1\n\n2\n"),
            [num("1"), Kind::Newline, num("2"), Kind::Newline]
        );
        assert_eq!(kinds("(1\n)"), [Kind::Op("("), num("1"), Kind::Op(")")]);
        assert_eq!(kinds("1\\\n+2"), [num("1"), Kind::Op("+"), num("2")]);
        assert!(tokenize(" 1").unwrap().indented);
        assert!(!tokenize("  \n1").unwrap().indented);
        assert!(!tokenize(" \u{c}1").unwrap().indented);
    }

    #[test]
    fn nesting_stops_at_pythons_level() {
        let nest = |n| format!("{}1{}", "(".repeat(n), ")".repeat(n));
        assert!(tokenize(&nest(200)).is_ok());
        assert!(tokenize(&nest(201)).is_err());
        assert!(tokenize("(1").is_err());
        assert!(tokenize("1)").is_ok());
    }
}
