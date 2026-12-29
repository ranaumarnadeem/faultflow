# Collars from autoMBIST's spec flow

What `ff.py mbist-insert` reads of one `autombist generate` run per collar config, as
the real autoMBIST (openMBIST 6938308, in its Nix dev shell) wrote it. Each run is
the one mbist-insert makes:

```sh
autombist convert tests/fixtures/mbist_chip/mbist/<config> --algo <test> --out mbist.yml --force
# FaultFlow names the spec and its one controller so the wrapper,
# <name>_<controller>, is the config's wrapper_module_name
autombist generate mbist.yml --out out
```

| Directory | Config | Test | Spec name / controller | Wrapper |
|---|---|---|---|---|
| `march_c` | `sram_demo.yml` | march-c | `input_demo_8x16_scn4m` / `mbist` | `input_demo_8x16_scn4m_mbist` |
| `march_x` | `sram_demo_x.yml` | march-x | `input_demo_8x16_scn4m_mbist` / `x` | `input_demo_8x16_scn4m_mbist_x` |
| `march_c_prog` | `sram_demo_prog.yml` | march-c, programmable | `input_demo_8x16_scn4m_mbist` / `p` | `input_demo_8x16_scn4m_mbist_p` |
| `march_c_spare` | `spare_chip/mbist/spare.yml` | march-c | `spare_8x16` / `mbist` | `spare_8x16_mbist` |
| `march_c_fixed` | `spare_chip/mbist/plain.yml` | march-c | `spare_8x16` / `mbist` | `spare_8x16_mbist` |

The last three are from openMBIST 9671fe0 (0.9.3).

Kept: `build.json`, and the controller's `config.yml`, `manifest.json`, sources,
memory stub and testbench (`tb/tb_<wrapper>.sv`, whose `MBIST_MAX_CYCLES` bounds
the BIST). Machine paths are scrubbed from the JSON records (`build.json`'s `spec`,
the manifest's `generator.config_path` and `module_outdir`).

The RTL matches the collars the old `autombist generate --config --emit-manifest`
wrote (`../input_demo_8x16_scn4m`, `../input_demo_8x16_scn4m_march_x`), except for
comments and two FSM signals renamed (`substep_q` to `op_step_q`, `last_substep` to
`last_step`).
