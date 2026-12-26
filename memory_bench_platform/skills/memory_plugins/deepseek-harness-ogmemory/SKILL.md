# DeepSeek Harness × ogmemory

Use the [plugin example](../../../../examples/existing-services.md#deepseek-harness) with `MEMORY_BACKEND=ogmemory`.
Load @opengauss/ogmemory-dsh-plugin 0.2.1 for Harness 0.2.1-rc.2. The official plugin owns after_turn, dispose and compose. Do not perform a separate compact or inject recall text in Workload.

This experimental build requires explicit opt-in with `DSH_ALLOW_DEV_PLUGIN=true`. The manifest pins the source commit and SHA-256 digest of the packaged manifest and JavaScript files, normalized to LF. The run contract and analysis identify it as a non-release build.
