/// <reference types="vitest" />
import { defineConfig, loadEnv, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';
import svgr from 'vite-plugin-svgr';
import path from 'path';
import { readdirSync, readFileSync } from 'node:fs';

// Screenshot labels have no localized manifest field. Keep the English
// manifest at its original URL and serve real files for the other languages
// so Android can fetch them again when it updates an installed app.
function localizedManifests(): Plugin {
  const locales = path.join(import.meta.dirname, 'src/locale');
  const base = path.join(import.meta.dirname, 'public/site.webmanifest');
  const variants = new Map<string, () => string>();
  for (const file of readdirSync(locales)) {
    if (!file.endsWith('.json') || file === 'en.json') continue;
    const lang = file === 'jp.json' ? 'ja' : path.basename(file, '.json');
    variants.set(`/site.${lang}.webmanifest`, () => {
      const manifest = JSON.parse(readFileSync(base, 'utf8'));
      const { pwa } = JSON.parse(readFileSync(path.join(locales, file), 'utf8'));
      manifest.lang = lang;
      manifest.description = pwa.description;
      for (const shot of manifest.screenshots) {
        if (shot.src === '/install-chat.png') shot.label = pwa.chatScreenshot;
        if (shot.src === '/install-source.png') shot.label = pwa.sourceScreenshot;
      }
      return JSON.stringify(manifest);
    });
  }
  return {
    name: 'localized-manifests',
    configureServer(server) {
      server.middlewares.use((req, res, next) => {
        const render = variants.get(req.url?.split('?')[0] ?? '');
        if (!render) return next();
        res.setHeader('Content-Type', 'application/manifest+json');
        res.end(render());
      });
    },
    generateBundle() {
      for (const [url, render] of variants) {
        this.emitFile({ type: 'asset', fileName: url.slice(1), source: render() });
      }
    },
  };
}

// https://vitejs.dev/config/
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '');
  return {
    plugins: [react(), svgr(), localizedManifests()],
    resolve: {
      alias: {
        '@': path.resolve(import.meta.dirname, './src'),
      },
      // Radix keeps its body pointer-events lock in module scope. Any second copy
      // npm nests, now or after a future bump, can leave that lock stuck on <body>.
      dedupe: ['@radix-ui/react-dismissable-layer'],
    },
    server: {
      // The others are for visualFrame.test.ts and fileFrame.test.ts.
      fs: {
        allow: [
          '.',
          '../docsgpt/visuals/frame_src',
          '../docsgpt/file_viewer/frame_src',
        ],
      },
      // Extra dev hosts (e.g. a tailscale name) come from VITE_ALLOWED_HOSTS in
      // an untracked .env.local; machine-specific names stay out of the repo.
      allowedHosts: env.VITE_ALLOWED_HOSTS
        ? env.VITE_ALLOWED_HOSTS.split(',')
            .map((h) => h.trim())
            .filter(Boolean)
        : [],
      // Use polling for file watching when running inside Docker.
      // Native fs events do not propagate from Windows hosts into Linux
      // containers, so Chokidar falls back to polling which works reliably.
      watch: env.DOCKER
        ? { usePolling: true, interval: 300 }
        : undefined,
    },
    test: {
      environment: 'happy-dom',
      globals: true,
      include: ['src/**/*.test.{ts,tsx}'],
      setupFiles: ['./vitest.setup.ts'],
      // Style sheets are empty in tests, but for one read as text.
      css: { include: /\.css\?raw$/ },
    },
  };
});
