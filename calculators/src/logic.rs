//! `truth_table`: every row of a boolean expression.

use crate::unicode;
use std::rc::Rc;

use crate::errors::{self, Code};
use crate::pyfmt;
use crate::value::{Object, Value};

/// The longest expression accepted, in characters.
const MAX_LEN: usize = 2_000;
/// 2^16 rows is the largest table.
const MAX_VARS: usize = 16;
/// The deepest parentheses.
const MAX_NESTING: usize = 100;
/// The largest table written out, in bytes of JSON. 16 variables with names of
/// ten characters come to about 21 MB.
const MAX_OUTPUT: usize = 32 * 1024 * 1024;

/// Loosest first. The place in this list is the precedence.
const OPS: [&str; 5] = ["iff", "implies", "xor", "or", "and"];

enum Op {
    Const(bool),
    Var(usize),
    Not,
    /// An index into [`OPS`].
    Bin(usize),
}

struct Parser {
    tokens: Vec<String>,
    pos: usize,
    depth: usize,
    /// The program in evaluation order: operands before their operator.
    ops: Vec<Op>,
    vars: Vec<String>,
}

/// What may start a name: `str.isalpha` or `_`.
pub(crate) fn name_start(c: char) -> bool {
    unicode::is_alpha(c) || c == '_'
}

/// What may follow: `str.isalnum` or `_`.
pub(crate) fn name_part(c: char) -> bool {
    unicode::is_alnum(c) || c == '_'
}

fn tokenize(text: &str) -> Result<Vec<String>, String> {
    let chars: Vec<char> = text.chars().collect();
    let mut tokens = Vec::new();
    let mut i = 0;
    while let Some(&c) = chars.get(i) {
        let start = i;
        i += 1;
        if pyfmt::is_space(c) {
            continue;
        }
        if name_start(c) {
            while chars.get(i).is_some_and(|c| name_part(*c)) {
                i += 1;
            }
        } else if !matches!(c, '(' | ')') {
            return Err(format!(
                "unexpected character {} at position {start}",
                pyfmt::str_repr(c.encode_utf8(&mut [0; 4]))
            ));
        }
        let word: String = chars[start..i].iter().collect();
        tokens.push(word.to_lowercase());
    }
    Ok(tokens)
}

impl Parser {
    fn peek(&self) -> Option<&str> {
        self.tokens.get(self.pos).map(String::as_str)
    }

    fn eat(&mut self, word: &str) -> bool {
        let found = self.peek() == Some(word);
        self.pos += usize::from(found);
        found
    }

    fn unexpected(&self) -> String {
        let shown = self.peek().map_or("None".into(), pyfmt::str_repr);
        format!("unexpected token {shown}")
    }

    /// Precedence climbing over [`OPS`].
    fn expression(&mut self, loosest: usize) -> Result<(), String> {
        let mut negations = 0;
        while self.eat("not") {
            negations += 1;
        }
        self.primary()?;
        self.ops.extend((0..negations).map(|_| Op::Not));
        while let Some(level) = OPS.iter().position(|op| self.peek() == Some(op)) {
            if level < loosest {
                break;
            }
            self.pos += 1;
            // `a implies b implies c` is `a implies (b implies c)`. The others
            // group to the left.
            let right = level + usize::from(OPS[level] != "implies");
            self.expression(right)?;
            self.ops.push(Op::Bin(level));
        }
        Ok(())
    }

    fn primary(&mut self) -> Result<(), String> {
        if self.eat("(") {
            self.depth += 1;
            if self.depth > MAX_NESTING {
                return Err(format!("expression nesting too deep (max {MAX_NESTING})"));
            }
            self.expression(0)?;
            self.depth -= 1;
            return if self.eat(")") {
                Ok(())
            } else {
                Err("missing closing parenthesis".into())
            };
        }
        let name = match self.peek() {
            // PARITY: Python takes a stray `)` for a variable of that name, so
            // `a and )` has a table and `()` is missing its `)`.
            Some(t) if !OPS.contains(&t) && t != "not" => t.to_owned(),
            _ => return Err(self.unexpected()),
        };
        self.pos += 1;
        self.ops.push(match name.as_str() {
            "true" => Op::Const(true),
            "false" => Op::Const(false),
            _ => Op::Var(match self.vars.iter().position(|v| *v == name) {
                Some(i) => i,
                None => {
                    self.vars.push(name);
                    self.vars.len() - 1
                }
            }),
        });
        Ok(())
    }
}

fn parse(text: &str) -> Result<Parser, String> {
    let mut p = Parser {
        tokens: tokenize(text)?,
        pos: 0,
        depth: 0,
        ops: Vec::new(),
        vars: Vec::new(),
    };
    if p.tokens.is_empty() {
        return Err("empty expression".into());
    }
    p.expression(0)?;
    if p.pos != p.tokens.len() {
        return Err(p.unexpected());
    }
    Ok(p)
}

/// The value of the program under one assignment.
fn eval(ops: &[Op], vars: &[bool], stack: &mut Vec<bool>) -> bool {
    stack.clear();
    for op in ops {
        let value = match op {
            Op::Const(b) => *b,
            Op::Var(i) => vars[*i],
            Op::Not => !stack.pop().unwrap_or(false),
            Op::Bin(op) => {
                let b = stack.pop().unwrap_or(false);
                let a = stack.pop().unwrap_or(false);
                match OPS[*op] {
                    "iff" => a == b,
                    "implies" => !a || b,
                    "xor" => a != b,
                    "or" => a || b,
                    _ => a && b,
                }
            }
        };
        stack.push(value);
    }
    stack.pop().unwrap_or(false)
}

/// The truth table of an expression over `and`, `or`, `not`, `xor`,
/// `implies`, `iff`, `true`, `false` and up to 16 variables.
#[must_use]
pub fn truth_table(expression: &str) -> Object {
    if expression.chars().count() > MAX_LEN {
        return errors::uncoded(format!("expression too long (max {MAX_LEN} chars)"));
    }
    let parsed = match parse(expression) {
        Ok(parsed) => parsed,
        Err(e) => return errors::uncoded(format!("parse error: {e}")),
    };
    let count = parsed.vars.len();
    if count > MAX_VARS {
        return errors::uncoded(format!(
            "too many variables ({count} > {MAX_VARS}); table would have 2^{count} rows"
        ));
    }
    // Columns are in name order; `order[k]` is the variable in column k.
    let mut order: Vec<usize> = (0..count).collect();
    order.sort_by(|a, b| parsed.vars[*a].cmp(&parsed.vars[*b]));
    let names: Vec<Rc<str>> = order
        .iter()
        .map(|i| parsed.vars[*i].as_str().into())
        .collect();
    let result: Rc<str> = "result".into();
    let answer = |rows: Vec<Value>, satisfiable: bool, tautology: bool| {
        let mut out = Object::new();
        out.set("ok", true);
        out.set("expression", expression);
        out.set(
            "variables",
            names.iter().map(|n| (&**n).into()).collect::<Vec<Value>>(),
        );
        out.set("row_count", 1usize << count);
        out.set("rows", rows);
        out.set("satisfiable", satisfiable);
        out.set("tautology", tautology);
        out
    };

    // Every row repeats every name, so the length is known before any is built.
    // A column is `"name":false,` and the last is `"result":false`, which takes
    // the place of a variable called that. A variable is true, one byte
    // shorter, in half of the rows. What is not known yet counts as false.
    let columns = || names.iter().filter(|name| **name != result);
    let row = columns().map(|name| name.len() + 9).sum::<usize>() + 17;
    let trues = (columns().count() << count) / 2;
    let around = answer(Vec::new(), false, false).to_json().len();
    if around + (row << count) - trues > MAX_OUTPUT {
        return errors::coded(
            Code::ResourceExhausted,
            format!(
                "the table would be over the limit of {MAX_OUTPUT} bytes; use shorter names or \
                 fewer variables"
            ),
        );
    }
    let mut rows = Vec::with_capacity(1 << count);
    let (mut satisfiable, mut tautology) = (false, true);
    let mut vars = vec![false; count];
    let mut stack = Vec::new();
    for bits in 0..1usize << count {
        let mut row = Object::new();
        for (column, name) in names.iter().enumerate() {
            let value = bits >> (count - 1 - column) & 1 == 1;
            vars[order[column]] = value;
            row.set(name.clone(), value);
        }
        let value = eval(&parsed.ops, &vars, &mut stack);
        satisfiable |= value;
        tautology &= value;
        // PARITY: a variable that is itself called `result` loses its column.
        row.set(result.clone(), value);
        rows.push(Value::Object(row));
    }
    answer(rows, satisfiable, tautology)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tautology(e: &str) -> bool {
        truth_table(e).get("tautology") == Some(&Value::Bool(true))
    }

    #[test]
    fn implies_groups_to_the_right() {
        assert!(tautology("a implies b implies a"));
        assert!(!tautology("(a implies b) implies a"));
    }

    #[test]
    fn precedence() {
        assert!(tautology("(a or b and c) iff (a or (b and c))"));
        assert!(tautology("(not a and b) iff ((not a) and b)"));
        assert!(tautology("(a xor b or c) iff (a xor (b or c))"));
    }

    #[test]
    fn sixteen_variables_is_the_limit() {
        let names: Vec<String> = (0..17).map(|i| format!("v{i}")).collect();
        let sixteen = truth_table(&names[..16].join(" and "));
        assert_eq!(sixteen.get("row_count"), Some(&65_536u64.into()));
        assert!(!truth_table(&names.join(" and ")).is_ok());
    }
}
