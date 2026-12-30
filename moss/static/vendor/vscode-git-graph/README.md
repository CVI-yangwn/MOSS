# VS Code Git Graph renderer

Only the browser graph renderer is vendored, not the VS Code extension host or its actions.
This snapshot reports version `1.4.6`. Use the exact revision, not a moving branch or
the latest extension: the upstream license changed after this revision.

- Repository: https://github.com/mhutchie/vscode-git-graph
- Revision: `4af8583a42082b2c230d2c0187d4eaff4b69c665`
- [Source](https://github.com/mhutchie/vscode-git-graph/blob/4af8583a42082b2c230d2c0187d4eaff4b69c665/web/graph.ts): `web/graph.ts`, raw SHA-256 `ff3a7e5b62a63e9f9e9b773805fd689e57c80a675789626697c4748295a1b361`
- [License at this revision](https://github.com/mhutchie/vscode-git-graph/blob/4af8583a42082b2c230d2c0187d4eaff4b69c665/LICENSE): MIT, included in `LICENSE`.

`graph.js` is compiled using TypeScript 5.9.3 `transpileModule` with target ES2020,
module None, removeComments enabled and LF newlines. The output is enclosed in
`const GitGraphRenderer = (() => { ... return Graph; })();` to isolate its classes.
The layout and drawing algorithms are unchanged. The Vue adapter, styles and session
API are maintained separately by CCM. No npm dependency is needed at runtime.
