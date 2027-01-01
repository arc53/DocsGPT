// Runs in a viewer's worker before the viewer's own code, and leaves it only what it needs, like guards.js in the page.
(() => {
  Object.defineProperty(URL, 'createObjectURL', { value: undefined, writable: false, configurable: false });
  for (const name of ['WebTransport', 'Worker', 'SharedWorker', 'importScripts'])
    for (let object = self; object; object = Object.getPrototypeOf(object))
      if (Object.hasOwn(object, name))
        Object.defineProperty(object, name, { value: undefined, writable: false, configurable: false });
})();
