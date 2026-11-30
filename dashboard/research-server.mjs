import { createResearchModel } from './lib/research-model.mjs';
import { readOnlyServer, argumentsFrom, launch } from './lib/http.mjs';

export function createResearchServer(options = {}) {
  const model = createResearchModel(options);
  return readOnlyServer({ assets: new Map([
    ['/', ['research-index.html', 'text/html']], ['/app.js', ['research-app.js', 'text/javascript']],
    ['/ui.js', ['ui.js', 'text/javascript']], ['/styles.css', ['styles.css', 'text/css']], ['/microstructure.css', ['microstructure.css', 'text/css']],
  ]), route(path) {
    if (path === '/api/research') return model.build();
    if (path.startsWith('/api/research/candidates/')) return model.candidate(path.slice('/api/research/candidates/'.length));
  } });
}
export const researchArguments = argv => argumentsFrom(argv, { port: 8788, researchRoot: process.env.RESEARCH_ARTIFACT_ROOT },
  { '--port': 'port', '--research-root': 'researchRoot' });
launch(import.meta.url, createResearchServer, () => researchArguments(process.argv.slice(2)), 'RESEARCH / DEVELOPMENT DASHBOARD');
