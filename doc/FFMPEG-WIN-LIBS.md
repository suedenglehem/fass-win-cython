# The Windows FFmpeg bundle — what ships, what the target machine needs

Scanned 2026-12-03 on the shipped build
(`windows\FFmpeg-fdk-cuda75-ptx-dynamic-win64`, the pinned
`dynamic-fdk-cuda75-ptx` release — libfdk_aac + xHE-AAC, NVENC, the 11
CUDA filters, libvmaf, and the fork's `vca`/`vca_cuda`).

Method: `dumpbin /dependents` over the WHOLE closure — the 3 exes plus
all 137 DLLs (140 targets), every imported DLL name collected
(183 distinct), each one classified as "file present in `bin\`" /
"file present in a Windows system dir" / "nowhere".

| bucket | count | meaning |
|---|---:|---|
| satisfied inside `bin\` | **137** | every shipped DLL is needed; the closure is closed |
| satisfied by Windows | **46** | inbox Windows 10/11 system DLLs — do NOT ship |
| nowhere | **0** | no gap: nothing extra to install |

**Ship the folder as it is** — `bin\` (143 files: 3 exes + 3 `.cmd`
wrappers + 137 DLLs, 314 MiB), plus `model\` (the libvmaf v0.6.1 + 4k
jsons the fdk build's libvmaf has no built-in models without) and
`examples\`. Keep the DLLs next to the exes: they load from the exe's own
folder, so no MSYS2, no build system, no `PATH` entry is required.

## What the target machine must have

* **Windows 10+ (x64)** — the UCRT is inbox there. The 15
  `api-ms-win-crt-*` + `api-ms-win-core-synch-l1-2-0` imports are API-set
  contracts resolved from `ucrtbase.dll` (the downlevel stubs live in
  `System32\downlevel`). Windows 8.1/7 need the UCRT update (KB2999226)
  first — untested here.
* **No Visual C++ runtime.** The build is GCC: nothing imports
  `msvcp140.dll`/`vcruntime140.dll`. The GCC runtime ships in `bin\` as
  `libgcc_s_seh-1.dll` + `libwinpthread-1.dll`.
* **NVIDIA driver** for the CUDA filters (`vca_cuda`, `scale_cuda`,
  `overlay_cuda`, `yadif_cuda`, …) — `nvcuda.dll`/`nvml.dll` from the
  driver, not from us. The filters are compute_75 **PTX**, so the driver
  JITs them across sm_75…sm_120: no per-arch build per card.
* **Vulkan / OpenCL ICD** for `*_vulkan` / `*_opencl` filters —
  `vulkan-1.dll` and `opencl.dll` come from the GPU driver by design (the
  bundled loader stubs are not used).
* **Fonts** for `drawtext`/subtitles: use the `.cmd` wrappers
  (`ffmpeg.cmd`, `ffprobe.cmd`) — they set `FONTCONFIG_FILE`. Plain
  `ffmpeg.exe` runs fine and only prints fontconfig warnings.

The 46 system imports, by group:

| group | DLLs |
|---|---|
| UCRT contracts | `api-ms-win-crt-{runtime,stdio,string,heap,private,convert,locale,math,filesystem,environment,process,time,utility,multibyte,conio}`, `api-ms-win-core-synch-l1-2-0` |
| kernel / base | `kernel32` (140 importers), `ntdll`, `advapi32`, `rpcrt4`, `shell32`, `shlwapi`, `userenv`, `version`, `user32`, `gdi32`, `msimg32`, `winmm` |
| crypto / network | `bcrypt`, `bcryptprimitives`, `crypt32`, `ncrypt`, `secur32`, `wldap32`, `ws2_32`, `wsock32` |
| COM / UI | `ole32`, `oleaut32`, `usp10`, `dwrite`, `d2d1`, `avicap32`, `avrt` |

## Proof it is self-contained

`PATH` stripped to `C:\Windows\System32;C:\Windows`, `FONTCONFIG_FILE`
cleared, run from an unrelated cwd:

* `ffmpeg -f lavfi -i nullsrc -c:v libx265 min_hevc.mp4` → exit 0 (4 KB)
* `ffprobe -show_entries format=duration titan.mp4` → `duration=20.079`, exit 0
* `ffmpeg -vf "vca=blocksize=16:file=vca_min.csv" -f null -` → exit 0,
  25 CSV rows (`POC,E,h`)

Note the `file=`/`model=` form: the filtergraph option parser splits on
`:`, so pass **repo-relative paths with `/`** (or a bare filename plus
the right cwd) — `file=H:/…` dies in the parser. `fass` does this for
vca/vmaf already.

## Rebuilding (only if you change the build)

Not needed to deploy. For the source of the build itself:
`suedenglehem/ffmpeg-sm_75_120-win10`, `dynamic/configure-dynamic.sh` +
`build-dynamic.sh`, PTX-only gencode (`-gencode arch=compute_75,code=compute_75`
— `-ptx` forbids a second `-gencode`), and `build/vca-parity.sh` (12/12
CPU/GPU parity) in that repo.
