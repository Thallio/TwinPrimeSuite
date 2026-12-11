# Windows setup

## PRST for primality testing

Save your profile in **Configure hardware**, then open **Install required downloads** and choose **Download PRST 14.0**. The helper downloads from the upstream release and verifies SHA-256. If 7-Zip is available, it extracts into a new local folder. You can also select **Browse for PRST.exe** to use an existing copy. Install **KaTeX and Plotly.js** in the same window. The launcher enables the Lab and Orchestrator once the hardware profile and both downloads are ready.

### Manual download

1. Open the [official PRST v14.0 release](https://github.com/patnashev/prst/releases/tag/v14.0) and download `prst-14.0-win64.7z` under **Assets**.
2. Check the downloaded archive in PowerShell.

   ```powershell
   Get-FileHash -Algorithm SHA256 .\prst-14.0-win64.7z
   ```

   The published SHA-256 is `efe94279667e3b10c2c4b55b65b2233f23b688a7debf301253d65cddc30d33a6`. [Official checksums](https://github.com/patnashev/prst/releases/expanded_assets/v14.0)
3. Extract the archive and keep `PRST.exe` beside `libgmp-gw1.dll`.
4. In **Install required downloads**, browse to the extracted `PRST.exe`. The path is saved when you select it.

## Optional experimental CUDA sieve

Keep the CPU sieve selected for a standard setup. To try the CUDA sieve, use a compatible NVIDIA GPU and driver, install the CUDA Toolkit, and make sure `nvcc` is on `PATH`. In the Hardware Profiler, select **CUDA GPU Sieve [Experimental]** and save. CUDA accelerates sieving. PRST primality tests run on the CPU.

## Release checklist

- Include the completed root [MIT license](LICENSE) in the release.
- Include the third-party notices and license files with any bundled Web Lab assets.
- Keep PRST binaries out of the repository and release archive. Link to the official upstream release from both the README and the unified launcher. Keep **Browse for PRST.exe** available for a user-installed copy.
- Include the CUDA sieve source in the source release. Expose **CUDA GPU Sieve (Experimental)** through the unified launcher's Hardware Profiler. Make CPU the default for new profiles and test CPU fallback when the optional CUDA build is unavailable.
