// Links. The guards give a viewer a <file-link> for each <a>, so a click does nothing by itself. A web or mail address
// goes to the app, which checks it and asks the reader. The viewers follow the links inside a file on their own.

const LEAVES_FILE = /^\s*(https?|mailto):/i;
const openLink = (address) => {
  if (LEAVES_FILE.test(address)) send('link', { url: String(address).trim() });
};
/** Sends the address of the link an event came through, if it leaves the file. */
const followLink = (event) => {
  if (!event.isTrusted) return;
  const link = event.composedPath().find((node) => node.localName === LINK_TAG && node.hasAttribute('href'));
  const address = link?.getAttribute('href');
  if (!address || !LEAVES_FILE.test(address)) return;
  event.preventDefault();
  event.stopImmediatePropagation(); // office-engine would open it a second time
  openLink(address);
};
addEventListener('click', followLink, true);
addEventListener('auxclick', (event) => event.button === 1 && followLink(event), true);
addEventListener('keydown', (event) => event.key === 'Enter' && followLink(event), true);
// Shapes of a presentation open their address like this.
lock(window, 'open', (address) => {
  if (readerIsHere()) openLink(address);
  return null;
});

// office-engine looks for its links as `a[...]`.
const asFileLink = (selector) =>
  typeof selector === 'string' && selector.includes('a[')
    ? selector.replace(/(^|[\s,(>+~])a(?=\[)/g, `$1${LINK_TAG}`)
    : selector;
for (const [prototype, names] of [
  [Element.prototype, ['closest', 'matches', 'querySelector', 'querySelectorAll']],
  [Document.prototype, ['querySelector', 'querySelectorAll']],
])
  for (const name of names) {
    const method = prototype[name];
    prototype[name] = function (selector) {
      return apply(method, this, [asFileLink(selector)]);
    };
  }
