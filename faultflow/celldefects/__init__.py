"""Cell defect tables: which input patterns of a standard cell show each defect inside
it, found by breaking the cell's transistor netlist in SPICE.

Built once per library and spec (``ff.py build-cell-defects``) and only read after that.
The package needs a PDK and a SPICE simulator to build, neither to read, and imports
nothing of the campaign code (runner, scan, db)."""
