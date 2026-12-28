# Third-Party Notices

CodeKeel is licensed under the [Apache License, Version 2.0](LICENSE).
This document records all third-party components bundled directly in this
repository/distribution as well as core runtime, optional, and development
dependencies declared by the project.

---

## 1. Bundled Third-Party Software (Distributed with CodeKeel)

### 1.1 `elkjs` — Eclipse Layout Kernel for JavaScript

- **Bundled Path**: `src/codekeel/web/vendor/elk.bundled.js`
  (also copied unmodified to `static/shell/apps/codekeel-elk.js` when running `codekeel install-marglot-assets`)
- **File SHA-256**: `f17e0d78eb2b7262907c4503376399f75a4c6e78cfbc6ad677c94a3def5cd54c`
- **Copyright** (from embedded file headers):
  `Copyright (c) 2017, 2021 Kiel University and others.`
- **Upstream SPDX Identifier**: `EPL-2.0 OR GPL-3.0-or-later`
- **Elected License**: **Eclipse Public License 2.0 (`EPL-2.0`)**
- **License Text**: <https://www.eclipse.org/legal/epl-2.0/>
- **Upstream Source Code**:
  - JavaScript distribution (`elkjs`): <https://github.com/kieler/elkjs>
  - Eclipse Layout Kernel (`ELK`): <https://github.com/eclipse-elk/elk> (<https://www.eclipse.org/elk/>)

**Distribution & EPL-2.0 Compliance Notes**:

1. CodeKeel distributes `elk.bundled.js` **unmodified** as an independent,
   standalone client-side file under the terms of the **Eclipse Public License
   2.0 (`EPL-2.0`)** and does not elect the `GPL-3.0-or-later` secondary license.
2. All original copyright notices, license notices, and SPDX headers embedded in
   `elk.bundled.js` are preserved intact.
3. CodeKeel interacts with `elk.bundled.js` strictly as a separate program
   through its standard JavaScript layout API; no `elkjs` source code is
   modified or combined into CodeKeel's Apache-2.0 Python or JavaScript source
   files.
4. Corresponding upstream source code for `elkjs` and Eclipse Layout Kernel is
   publicly available at the official repositories listed above.

### 1.2 Brand Asset Font Outlines (Documentation Assets Only)

The static SVG logo assets under `docs/brand/` contain vector path outlines
derived from the following open-source typefaces (documented in
`docs/brand/README.md`). No font binary files are bundled or packaged into the
Python distribution:

| Typeface | License | Upstream Repository |
| --- | --- | --- |
| IBM Plex Sans SemiBold | `OFL-1.1` (SIL Open Font License 1.1) | <https://github.com/IBM/plex> |
| Noto Sans SC SemiBold | `OFL-1.1` (SIL Open Font License 1.1) | <https://github.com/notofonts/noto-cjk> |

---

## 2. Core Runtime Dependencies (Not Bundled)

The following libraries are declared in `pyproject.toml` under
`[project.dependencies]` and installed separately by the user's package manager:

| Package | Version Spec | License | Copyright / Attribution | Upstream Repository |
| --- | --- | --- | --- | --- |
| `rustworkx` | `>=0.15` | `Apache-2.0` | Qiskit / IBM Quantum & rustworkx Contributors | <https://github.com/Qiskit/rustworkx> |
| `PyYAML` | `>=6.0` | `MIT` | Copyright (c) 2017-2021 Ingy döt Net; Copyright (c) 2006-2016 Kirill Simonov | <https://github.com/yaml/pyyaml> |

---

## 3. Optional Language Parser Dependencies (Not Bundled)

The following libraries are declared under `[project.optional-dependencies]`
(`ts`, `cpp`, `clang`, `all`) and installed only when explicitly requested:

| Package | Version Spec | License | Copyright / Attribution | Upstream Repository |
| --- | --- | --- | --- | --- |
| `tree-sitter` | `>=0.23` | `MIT` | Copyright (c) 2019 Max Brunsfeld, GitHub | <https://github.com/tree-sitter/py-tree-sitter> |
| `tree-sitter-typescript` | `>=0.23` | `MIT` | Copyright (c) 2017 Max Brunsfeld | <https://github.com/tree-sitter/tree-sitter-typescript> |
| `tree-sitter-cpp` | `>=0.23` | `MIT` | Copyright (c) 2014 Max Brunsfeld | <https://github.com/tree-sitter/tree-sitter-cpp> |
| `libclang` | `>=18.1` | `Apache-2.0` | Python package by Tao He; bundles libclang from the LLVM Project | <https://github.com/sighingnow/libclang> |

---

## 4. Development & Optional External Tooling (Not Bundled)

### 4.1 Development Dependencies (`[project.optional-dependencies.dev]`)

Used solely for local development, linting, and testing; not required at runtime:

| Package | Version Spec | License | Upstream Repository |
| --- | --- | --- | --- |
| `pytest` | `>=8.0` | `MIT` | <https://github.com/pytest-dev/pytest> |
| `pytest-xdist` | `>=3.5` | `MIT` | <https://github.com/pytest-dev/pytest-xdist> |
| `ruff` | `>=0.6` | `MIT` | <https://github.com/astral-sh/ruff> |

### 4.2 Optional External Adapters & Host Plugins

CodeKeel's adapter layer can optionally consume index files or CLI output from
user-installed external tools (`SCIP`, `clangd`, `Tach`, `dependency-cruiser`),
and exposes an optional `marglot.plugins` entry point (which lazily imports
`marglot` and `fastapi` only when loaded inside a Marglot host). None of these
external tools or host libraries are bundled or required by CodeKeel.

---

## 5. Repository License Audit Summary

A repository-wide audit of source, web, script, and asset files confirms:

- `src/codekeel/web/vendor/elk.bundled.js` is the **only** vendored third-party
  code file distributed inside the `codekeel` package.
- All core runtime and optional Python dependencies are permissively licensed
  (`Apache-2.0` or `MIT`).
- No GPL-only or AGPL (strong copyleft) code or dependencies are bundled or
  required by CodeKeel (for dual-licensed `elkjs`, CodeKeel elects `EPL-2.0`
  and redistributes the file unmodified).
