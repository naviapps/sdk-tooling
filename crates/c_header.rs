use std::{
    collections::{BTreeMap, BTreeSet},
    ffi::OsStr,
};

enum HeaderToken<'a> {
    Word(&'a [u8]),
    HorizontalSpace,
    OtherSpace,
    LineEnd(u8),
    Literal,
    Punctuation(u8),
}

fn c_word_byte(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || byte == b'_'
}

pub(super) fn identifier(value: &OsStr) -> Option<&str> {
    let value = value.to_str()?;
    let (&first, rest) = value.as_bytes().split_first()?;
    ((first.is_ascii_alphabetic() || first == b'_') && rest.iter().copied().all(c_word_byte))
        .then_some(value)
}

fn header_tokens(mut bytes: &[u8]) -> impl Iterator<Item = HeaderToken<'_>> {
    use HeaderToken::*;
    std::iter::from_fn(move || {
        let &first = bytes.first()?;
        let (length, token) = match bytes {
            [b'/', b'/', tail @ ..] => {
                let end = tail.iter().position(|byte| matches!(byte, b'\n' | b'\r'));
                (2 + end.unwrap_or(tail.len()), HorizontalSpace)
            }
            [b'/', b'*', ..] => {
                let mut end = 2;
                let mut token = HorizontalSpace;
                while end < bytes.len() {
                    if bytes[end..].starts_with(b"*/") {
                        end += 2;
                        break;
                    }
                    if matches!(bytes[end], b'\n' | b'\r') {
                        token = LineEnd(bytes[end]);
                    }
                    end += 1;
                }
                (end, token)
            }
            [quote @ (b'"' | b'\''), ..] => {
                let mut end = 1;
                while let Some(&byte) = bytes.get(end) {
                    end += 1;
                    if byte == *quote {
                        break;
                    }
                    if byte == b'\\' && end < bytes.len() {
                        end += 1;
                    }
                }
                (end, Literal)
            }
            _ if c_word_byte(first) => {
                let end = bytes
                    .iter()
                    .position(|&byte| !c_word_byte(byte))
                    .unwrap_or(bytes.len());
                (end, Word(&bytes[..end]))
            }
            [b' ' | b'\t', ..] => (1, HorizontalSpace),
            [b'\x0b' | b'\x0c', ..] => (1, OtherSpace),
            [b'\n' | b'\r', ..] => (1, LineEnd(first)),
            _ => (1, Punctuation(first)),
        };
        bytes = &bytes[length..];
        Some(token)
    })
}

fn abi_literal(tokens: &[HeaderToken<'_>]) -> Option<u32> {
    let [HeaderToken::Word(bytes @ [b'1'..=b'9', ..])] = tokens else {
        return None;
    };
    let digits = match bytes {
        [digits @ .., b'u' | b'U'] => digits,
        _ => bytes,
    };
    std::str::from_utf8(digits).ok()?.parse().ok()
}

type MacroDefinitions = fn(&[u8]) -> Option<bool>;

fn platform_condition(
    kind: &[u8],
    tokens: &[HeaderToken<'_>],
    defined: MacroDefinitions,
) -> Option<bool> {
    use HeaderToken::*;
    match (kind, tokens) {
        (b"ifdef", [Word(name)]) => defined(name),
        (b"ifndef", [Word(name)]) => defined(name).map(|value| !value),
        (
            b"if" | b"elif",
            [
                Word(b"defined"),
                Punctuation(b'('),
                Word(name),
                Punctuation(b')'),
            ],
        ) => defined(name),
        (
            b"if" | b"elif",
            [
                Punctuation(b'!'),
                Word(b"defined"),
                Punctuation(b'('),
                Word(name),
                Punctuation(b')'),
            ],
        ) => defined(name).map(|value| !value),
        _ => None,
    }
}

struct Branch {
    visible: bool,
    alternative: bool,
}

impl Branch {
    fn select(reachable: bool, condition: Option<bool>) -> Self {
        // Unknown conditions keep both branches available, including include guards.
        Self {
            visible: reachable && condition != Some(false),
            alternative: reachable && condition != Some(true),
        }
    }
}

fn platform_directive(
    tokens: &[HeaderToken<'_>],
    guards: &mut Vec<Branch>,
    defined: MacroDefinitions,
) {
    use HeaderToken::*;
    let [Punctuation(b'#'), Word(kind), expression @ ..] = tokens else {
        return;
    };
    match *kind {
        b"if" | b"ifdef" | b"ifndef" => guards.push(Branch::select(
            guards.last().is_none_or(|guard| guard.visible),
            platform_condition(kind, expression, defined),
        )),
        b"elif" | b"else" => {
            if let Some(guard) = guards.last_mut() {
                let condition = if *kind == b"else" {
                    Some(true)
                } else {
                    platform_condition(kind, expression, defined)
                };
                *guard = Branch::select(guard.alternative, condition);
            }
        }
        b"endif" => {
            guards.pop();
        }
        _ => {}
    }
}

pub(super) struct CHeader<'a> {
    pub(super) functions: BTreeSet<&'a str>,
    versions: BTreeMap<&'a [u8], Option<u32>>,
}

impl<'a> CHeader<'a> {
    pub(super) fn parse(text: &'a str, prefix: &str, defined: Option<MacroDefinitions>) -> Self {
        use HeaderToken::*;
        let mut functions = BTreeSet::new();
        let mut versions = BTreeMap::new();
        let mut pending = None;
        let mut directive = Vec::new();
        let mut guards = Vec::<Branch>::new();
        let mut line_start = true;
        // Both views see the same tokens. Quoted text cannot supply a function name
        // or an integer macro value.
        for token in header_tokens(text.as_bytes()).chain([LineEnd(b'\n')]) {
            let visible = guards.last().is_none_or(|guard| guard.visible);
            if visible {
                match token {
                    Word(word)
                        if word.starts_with(prefix.as_bytes()) && word.len() > prefix.len() =>
                    {
                        pending = Some(std::str::from_utf8(word).unwrap());
                    }
                    Punctuation(b'(') => functions.extend(pending.take()),
                    HorizontalSpace | OtherSpace | LineEnd(_) | Literal => {}
                    _ => pending = None,
                }
            }
            match token {
                HorizontalSpace => {}
                LineEnd(byte) => {
                    if visible
                        && let [Punctuation(b'#'), Word(b"define"), Word(name), rest @ ..] =
                            directive.as_slice()
                    {
                        versions
                            .entry(*name)
                            .and_modify(|value| *value = None)
                            .or_insert_with(|| abi_literal(rest));
                    }
                    if let Some(defined) = defined {
                        platform_directive(&directive, &mut guards, defined);
                    }
                    directive.clear();
                    // A bare CR ends the value without starting a new directive.
                    line_start = byte == b'\n';
                }
                _ => {
                    if !directive.is_empty() || (line_start && matches!(token, Punctuation(b'#'))) {
                        directive.push(token);
                    }
                    line_start = false;
                }
            }
        }
        Self {
            functions,
            versions,
        }
    }

    pub(super) fn version(&self, name: &OsStr) -> Result<u32, String> {
        let name = identifier(name).ok_or("A C identifier macro name is required")?;
        self.versions
            .get(name.as_bytes())
            .copied()
            .flatten()
            .ok_or_else(|| format!("Declare one positive uint32 ABI version in {name}"))
    }
}
