import node from '@astrojs/node';
import react from '@astrojs/react';
import { defineConfig, sessionDrivers } from 'astro/config';
import emdash, { local } from 'emdash/astro';
import { sqlite } from 'emdash/db';

const data = './data';

export default defineConfig({
  output: 'server',
  adapter: node({ mode: 'standalone' }),
  session: { driver: sessionDrivers.fs({ base: '/app/data/sessions' }) },
  integrations: [react(), emdash({
    database: sqlite({ url: `file:${data}/emdash.db` }),
    storage: local({ directory: `${data}/uploads`, baseUrl: '/_emdash/api/media/file' }),
    fonts: false,
    registry: false,
    updateCheck: false,
  })],
});
