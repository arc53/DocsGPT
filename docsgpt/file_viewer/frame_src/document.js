// The document fills the panel and scrolls there. Its tables, styles and drawings belong to the file.
const root = document.documentElement;
const send = (type, data) => parent.postMessage({ type, ...data }, '*');
const replaceEach = (text, pattern, change) => text.replace(pattern, change);
const setAttribute = (element, name, value) => element.setAttribute(name, value);
const removeAttribute = (element, name) => element.removeAttribute(name);
const makeAddress = URL.createObjectURL.bind(URL);
URL.createObjectURL = (blob) => makeAddress(blob.slice(0, blob.size, 'image/png'));
addEventListener('message', ({ source, data }) => {
  if (source === parent && data?.type === 'painted') receivePainted(data);
});
send('started');

// Parse off the page, then move the finished nodes once. Even a complete report can have its own head and body.
const source = document.getElementById('page');
const html = source.textContent;
source.remove();
document.currentScript.remove();
window.trustedTypes?.createPolicy('default', { createHTML: (value) => (value === html ? value : null) });
// A fragment would discard the document's own language, direction and root styles.
const page = new DOMParser().parseFromString(html, 'text/html');

const links = new WeakMap();
const ignored = [
  'script', 'noscript', 'link', 'meta', 'base', 'iframe', 'frame', 'frameset', 'fencedframe', 'portal', 'object',
  'embed', 'applet', 'template', 'input[type=password i]', 'input[type=file i]', '[autocomplete*="password" i]',
  '[autocomplete*="cc-" i]', '[autocomplete*="one-time-code" i]',
  ':is(set,animate)[attributeName$="href" i]',
].join();
page.querySelectorAll(ignored).forEach((element) => element.remove());
for (const element of page.querySelectorAll('*')) {
  const isLink = element.matches('a, area, math, math *');
  for (const { name, localName, value } of [...element.attributes]) {
    if (isLink && localName === 'href') {
      const address = value.trim();
      if (/^(?:#|https?:|mailto:)/i.test(address)) {
        links.set(element, address);
        element.setAttribute('role', 'link');
        element.setAttribute('tabindex', '0');
      }
      element.removeAttribute(name);
    } else if (/^on|^(?:autofocus|ping|target|download|formaction|action)$/i.test(name)) {
      element.removeAttribute(name);
    }
  }
  if (element.matches('input,textarea,select,form')) element.setAttribute('autocomplete', 'off');
  adoptPictures(element);
}

// Page fragments stay in this frame. The app owns the question about opening an external address.
const follow = (event) => {
  if (!event.isTrusted) return;
  const link = event.composedPath().find((node) => links.has(node));
  if (!link) return;
  event.preventDefault();
  const url = links.get(link);
  if (!url.startsWith('#')) {
    send('link', { url });
    return;
  }
  let name = url.slice(1);
  try {
    name = decodeURIComponent(name);
  } catch {
    // A literal percent sign in the name.
  }
  const target = document.getElementById(name) ?? document.getElementsByName(name)[0];
  if (target) target.scrollIntoView();
  else if (!name || name.toLowerCase() === 'top') scrollTo(0, 0);
};
addEventListener('click', follow, true);
addEventListener('auxclick', (event) => event.button === 1 && follow(event), true);
addEventListener('keydown', (event) => event.key === 'Enter' && !event.repeat && follow(event), true);
addEventListener('submit', (event) => event.preventDefault(), true);

for (const [from, to] of [[page.documentElement, root], [page.body, document.body]])
  for (const { name, value } of [...from.attributes]) to.setAttribute(name, value);
document.head.append(...page.head.childNodes);
document.body.append(...page.body.childNodes);
send('loaded');
send('ready');
