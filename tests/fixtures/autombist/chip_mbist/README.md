# autoMBIST chip fixtures (chip.json + build.json + the inserted netlist)

Two chips written by autoMBIST's spec flow (autoMBIST 0.8.1 with plain-JTAG
support, in its Nix dev shell, warptap 0.0.9):

```
autombist generate mbist.yml --out out
autombist add_jtag out/jtag.yml
```

`mbist.yml`: top `chip_mbist`, two controllers: `mbist1` (programmable, march-c)
on three single-port memories `ram0`..`ram2` (autoMBIST's `tests/hardware/sram_1rw.v`,
`we_active_low`), `mbist2` on the two-read/write memory `rf0`
(`tests/hardware/sram_2rw_dut.v`); every memory 4 address bits, 8 data bits.

- `ijtag/`: the generated `jtag.yml` as it is (`access: ijtag`, one branch per
  controller, IJTAG_ACCESS, the warptap placeholder IDCODE).
- `jtag/`: `jtag.yml` = `build: build.json`, `access: jtag`, `idcode: off`.

Each holds only what FaultFlow reads: `jtag/chip.json` and the files it records
(the netlist byte for byte: chip.json holds its SHA-256), `build.json`, and each
controller's `manifest.json` with its memories' blackbox stubs. The controllers'
RTL that `build.json` lists is left out on purpose: FaultFlow takes the
controllers from the netlist. Machine paths were scrubbed from `build.json`
(`spec`) and the manifests (`generator.config_path`, `module_outdir`) only.
`.gitattributes` keeps these files byte for byte (`-text`).
