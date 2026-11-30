# ASQL for VS Code

Syntax colours, go to definition (F12), hover, and problems underlined when you save.

The extension calls the `asql` command, so install ASQL first:

```bash
pip install git+https://github.com/VuongNM/asql
```

It is not on the Marketplace. Link this folder into your extensions folder and
restart VS Code:

```bash
ln -s "$(pwd)" ~/.vscode/extensions/asql
```

If `asql` is not on your PATH, set `asql.command` in settings to its full path.

This extension is new and has had little use. If something misbehaves,
[open an issue](https://github.com/VuongNM/asql/issues).
