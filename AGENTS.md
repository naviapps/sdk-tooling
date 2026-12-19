# SDK tooling

Own reusable Rust SDK distribution, consumer execution, and native build and inspection mechanisms. SDKs own their APIs, packages, fixtures, dependency policy and acceptance semantics. Hosts own product policy and native product receipts. VM Runner owns VM, credentials, isolation, transport and cleanup.

Use the native Rust CLI and immutable tooling revisions to verify distribution artifacts. SDKs pin reusable source-check workflows and their producer CLI by full commit. Historical SDK revisions use their original producer pins. Cargo package consumers must not need these developer tools. Validate actual source and artifact bytes; never reuse a test success as a cache result. Preserve explicit target/ABI/minimum-OS, source/notice provenance, safe publication and failure recovery.

Use Git on main and commit coherent, verified changes. The parent owns publication, CI/service and native VM operations. Do not change user/QA state, credentials, global tool configuration or sealed evidence. Use login:false and English maintained docs/comments.
