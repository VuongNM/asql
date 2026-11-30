// ASQL for VS Code. No build step and no npm packages: it shells out to the asql command.
const vscode = require("vscode");
const cp = require("child_process");
const path = require("path");

let warned = false;

function run(args, cwd) {
  const cmd = vscode.workspace.getConfiguration("asql").get("command") || "asql";
  return new Promise((resolve) => {
    cp.execFile(cmd, args, { cwd, timeout: 15000 }, (err, stdout) => {
      if (err && err.code === "ENOENT" && !warned) {
        warned = true; // say it once, not on every save
        vscode.window.showWarningMessage(
          `ASQL: the command "${cmd}" was not found. Install asql, or set asql.command to its full path.`);
      }
      try {
        resolve(JSON.parse(stdout));
      } catch (e) {
        resolve(null);
      }
    });
  });
}

async function lookup(document, position) {
  const file = document.uri.fsPath;
  return run(["def", file, String(position.line + 1), String(position.character + 1), "--json"],
             path.dirname(file));
}

function activate(context) {
  const problems = vscode.languages.createDiagnosticCollection("asql");
  context.subscriptions.push(problems);

  async function check(document) {
    if (document.languageId !== "asql") return;
    const found = await run(["check", "--json"], path.dirname(document.uri.fsPath));
    problems.clear();
    if (!Array.isArray(found)) return;
    const byFile = new Map();
    for (const p of found) {
      if (!p.file) continue;
      const line = Math.max(0, (p.line || 1) - 1);
      const d = new vscode.Diagnostic(new vscode.Range(line, 0, line, 1000), p.message,
                                      vscode.DiagnosticSeverity.Error);
      d.source = "asql";
      if (!byFile.has(p.file)) byFile.set(p.file, []);
      byFile.get(p.file).push(d);
    }
    for (const [file, list] of byFile) problems.set(vscode.Uri.file(file), list);
  }

  context.subscriptions.push(
    vscode.workspace.onDidSaveTextDocument(check),
    vscode.workspace.onDidOpenTextDocument(check),
    vscode.languages.registerDefinitionProvider("asql", {
      async provideDefinition(document, position) {
        const found = await lookup(document, position);
        if (!found) return null;
        return new vscode.Location(vscode.Uri.file(found.file), new vscode.Position(found.line - 1, 0));
      },
    }),
    vscode.languages.registerHoverProvider("asql", {
      async provideHover(document, position) {
        const found = await lookup(document, position);
        if (!found) return null;
        const text = new vscode.MarkdownString();
        text.appendMarkdown(`**${found.kind}** \`${found.name}\`\n\n`);
        if (found.text) text.appendCodeblock(found.text, found.kind === "model" ? "text" : "sql");
        return new vscode.Hover(text);
      },
    })
  );
  if (vscode.window.activeTextEditor) check(vscode.window.activeTextEditor.document);
}

module.exports = { activate, deactivate() {} };
