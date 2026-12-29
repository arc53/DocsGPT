// Stops loops that never end. guardLoops(code) rewrites the head of each loop so that it calls __loopTick on every
// round, and __loopTick (inner-frame.js) throws once the code has been looping for too long:
//
//   while (c)        ->  while (__loopTick() && (c))         also covers do..while
//   for (a; b; c)    ->  for (a; __loopTick() && (b); c)
//   for (x of list)  ->  for (x of __loopEach(list))
//
// Only heads change, so bodies without braces, labels, `break` and `continue` keep working. It reads tokens, it is not
// a parser: when the rewritten code doesn't parse, the caller runs the original. It can't see a regular expression that
// backtracks for ever, a function that calls itself after an `await`, or code the visual builds as text.

const WORD = /[\p{ID_Start}$_#][\p{ID_Continue}$\u200c\u200d]*/uy;
// After these words a slash starts a regular expression. After any other word it divides.
const BEFORE_REGEX = new Set(
  'return typeof case in of delete void throw new else do instanceof yield await'.split(' '),
);
const DECLARES = new Set(['const', 'let', 'var']);

function guardLoops(code) {
  const insertions = []; // [position, text], in the order they were found
  const open = []; // the brackets around the current position
  let at = 0;
  let afterValue = false; // whether the last token was a value: decides if a slash divides, and what `of` means
  let lastWord = '';
  let head = null; // set between `while`, `for`, `if` or `with` and its opening bracket
  let afterDot = false;
  let char = ';';

  const insert = (position, text) => insertions.push([position, text]);
  const innermost = () => open[open.length - 1];

  // Continues just after a ` or after the } of a ${ }.
  const skipTemplate = () => {
    for (; at < code.length; at++) {
      if (code[at] === '\\') at++;
      else if (code[at] === '`') {
        at++;
        afterValue = true;
        return;
      } else if (code[at] === '$' && code[at + 1] === '{') {
        at += 2;
        open.push({ bracket: '`' });
        afterValue = false;
        return;
      }
    }
  };
  const skipString = (quote) => {
    for (at++; at < code.length && code[at] !== quote; at++) if (code[at] === '\\') at++;
    at++;
    afterValue = true;
  };
  const skipRegex = () => {
    let inSet = false;
    for (at++; at < code.length; at++) {
      if (code[at] === '\\') at++;
      else if (code[at] === '[') inSet = true;
      else if (code[at] === ']') inSet = false;
      else if (code[at] === '/' && !inSet) break;
    }
    at++;
    while (/[a-z]/i.test(code[at] || '')) at++; // flags
    afterValue = true;
  };
  const readWord = (word, wasAfterDot, wordBefore) => {
    const top = innermost();
    at += word.length;
    if (wasAfterDot) {
      afterValue = true; // a property such as list.for
      return;
    }
    const names = DECLARES.has(wordBefore); // `let of` declares a variable called "of"
    if (word === 'of' && top?.loop === 'for' && !top.semicolons && !top.of && afterValue && !names) {
      top.of = true;
      if (!top.async) insert(at, ' __loopEach(');
      afterValue = false;
      return;
    }
    if (word === 'while' || word === 'for') head = { loop: word };
    else if (word === 'await' && head)
      head.async = true; // for await (...)
    else if (word === 'if' || word === 'with') head = { condition: true };
    lastWord = word;
    afterValue = !BEFORE_REGEX.has(word) && !head;
  };
  const closeRound = () => {
    const closed = open.pop() || {};
    if (closed.loop === 'while') insert(at, ')');
    if (closed.of && !closed.async) insert(at, ')');
    afterValue = !closed.loop && !closed.condition;
    at++;
  };
  // The second semicolon of for (a; b; c) ends the test, which may be empty.
  const countSemicolon = () => {
    const top = innermost();
    if (top?.loop !== 'for') return;
    top.semicolons++;
    if (top.semicolons === 1) top.testFrom = at + 1;
    if (top.semicolons === 2) {
      insert(top.testFrom, top.hasTest ? '__loopTick()&&(' : '__loopTick()');
      if (top.hasTest) insert(at, ')');
    }
  };

  while (at < code.length) {
    const before = char;
    const next = code[at + 1];
    if (/\s/.test(code[at])) {
      at++;
      continue;
    }
    if (code[at] === '/' && next === '/') {
      while (at < code.length && code[at] !== '\n') at++;
      continue;
    }
    if (code[at] === '/' && next === '*') {
      const end = code.indexOf('*/', at + 2);
      at = end < 0 ? code.length : end + 2;
      continue;
    }
    char = code[at];
    const wasAfterDot = afterDot;
    const wordBefore = lastWord;
    afterDot = false;
    lastWord = '';
    if (char !== ';' && innermost()?.loop && innermost().semicolons === 1) innermost().hasTest = true;

    WORD.lastIndex = at;
    const word = WORD.exec(code);
    if (char === '"' || char === "'") skipString(char);
    else if (char === '`') {
      at++;
      skipTemplate();
    } else if (/[0-9]/.test(char) || (char === '.' && /[0-9]/.test(next))) {
      at++;
      while (/[\w.]/.test(code[at] || '')) at++;
      afterValue = true;
    } else if (word) readWord(word[0], wasAfterDot, wordBefore);
    else if (char === '/' && !afterValue) skipRegex();
    else if ((char === '+' || char === '-') && next === char)
      at += 2; // x++ / 2 still divides
    else if (char === '.') {
      afterDot = code[at - 1] !== '.' && next !== '.'; // not the spread dots
      afterValue = false;
      at++;
    } else if (char === '(') {
      open.push({ bracket: '(', semicolons: 0, ...head });
      if (head?.loop === 'while') insert(at + 1, '__loopTick()&&(');
      head = null;
      afterValue = false;
      at++;
    } else if (char === ')') {
      head = null;
      closeRound();
    } else if (char === '{' || char === '[') {
      head = null;
      // An object, a list or a pattern (const { a } = b) is a value, a block of statements is not.
      const isPattern = DECLARES.has(wordBefore);
      open.push({ bracket: char, value: char === '[' || isPattern || (!afterValue && !/[;{}>)]/.test(before)) });
      afterValue = false;
      at++;
    } else if (char === '}' || char === ']') {
      head = null;
      const closed = open.pop() || {};
      at++;
      if (closed.bracket === '`') skipTemplate();
      else afterValue = char === ']' || !!closed.value;
    } else {
      head = null;
      if (char === ';') countSemicolon();
      afterValue = false;
      at++;
    }
  }

  let guarded = '';
  let copied = 0;
  // The sort is stable: two texts at one position stay in the order they were found.
  for (const [position, text] of insertions.sort((a, b) => a[0] - b[0])) {
    guarded += code.slice(copied, position) + text;
    copied = position;
  }
  return guarded + code.slice(copied);
}
