"""Generated Tcl checks only; physical DRC/STA/LVS require the EDA server."""
import inspect
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from test_screenshots import RUNNERS, load_runner


class WelltapGenerationTests(unittest.TestCase):
    def arguments(self, module):
        args = {name: parameter.default if parameter.default is not inspect.Parameter.empty else 1
                for name, parameter in inspect.signature(module.build_innovus_tcl).parameters.items()}
        args.update(top="top", netlist=Path("mapped.v"), lef_files=[], mmmc_file=Path("mmmc.tcl"),
                    outdir=Path("out"), site="unithd", routing_layers=["met1", "met2"],
                    filler_cells=[], stream_map=None, pwr_net="VDD", gnd_net="VSS",
                    pwr_pins=["VPWR", "VPB"], gnd_pins=["VGND", "VNB"],
                    antenna_diode_cell=None, tiehi_net=None, tielo_net=None)
        if "gds_libraries" in args:
            args["gds_libraries"] = [Path("stdcells.gds")]
        return args

    def test_both_runners_insert_before_mapping_placement_and_power_routing(self):
        for path in RUNNERS:
            with self.subTest(runner=path):
                module = load_runner(path)
                args = self.arguments(module)
                script = module.build_innovus_tcl(**args)
                self.assertLess(script.index("floorPlan "), script.index("addWellTap "))
                self.assertLess(script.index("addWellTap "), script.index("globalNetConnect VDD"))
                self.assertLess(script.index("addWellTap "), script.index("\nplaceDesign"))
                self.assertLess(script.index("addWellTap "), script.index("sroute -connect"))
                self.assertIn("set welltap_interval 14.0", script)
                self.assertIn("globalNetConnect {VDD} -type pgpin -pin VPWR -inst WELLTAP_*", script)
                self.assertIn("globalNetConnect {VSS} -type pgpin -pin VGND -inst WELLTAP_*", script)
                args.update(welltap_cell=None)
                self.assertNotIn("addWellTap ", module.build_innovus_tcl(**args))

    def test_writer_forwards_custom_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            for path in RUNNERS:
                module = load_runner(path)
                args = self.arguments(module)
                output = Path(temp) / "run.tcl"
                args.update(tcl_path=output, welltap_cell="custom_tap", welltap_interval=10.0)
                module.write_tcl(**args)
                self.assertIn("set welltap_cell {custom_tap}\nset welltap_interval 10.0", output.read_text())

    def test_rejects_invalid_configuration_before_tool_startup(self):
        for path in RUNNERS:
            module = load_runner(path)
            for interval in (0, -1, float("inf"), float("nan")):
                with self.assertRaises(ValueError):
                    module.build_welltap_tcl("tap", interval, "VDD", "VSS")
            with self.assertRaises(ValueError):
                module.build_welltap_tcl("tap; exit", 14, "VDD", "VSS")
            result = subprocess.run(["python3", str(path), "--welltap-interval", "nan"],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn("must be finite and positive", result.stderr)


@unittest.skipUnless(shutil.which("tclsh"), "Tcl interpreter required")
class WelltapTclTests(unittest.TestCase):
    def run_block(self, module, mode):
        with tempfile.TemporaryDirectory() as temp:
            script = Path(temp) / "test.tcl"
            script.write_text('''
set REPORTS_DIR [file dirname [info script]]
set mode [lindex $argv 0]
set inserted 0
set fixed 0
set connections {}
proc dbGet {args} {
    set query [lindex $args end]
    if {[lsearch -exact $args head.libCells.name] >= 0} {
        if {$::mode eq "missing"} {return {}}
        return master
    }
    if {[lsearch -exact $args top.insts.cell.name] >= 0} {
        if {[lsearch -exact $args -p2] < 0} {error "query must return instances, not masters"}
        if {!$::inserted || $::mode eq "empty"} {return {}}
        return {tap1 tap2}
    }
    if {[string match *.pStatus $query]} {return fixed}
    return $query
}
proc addWellTap {args} {
    if {$::mode eq "insert_error"} {error "forced insert failure"}
    if {[lsearch -exact $args -checkerboard] >= 0} {error "expected every row"}
    set ::inserted 1
}
proc dbSet {field value} {
    if {$value ne "fixed"} {error "tap must be fixed"}
    incr ::fixed
}
proc verifyWellTap {args} {
    if {$::mode eq "verify_error"} {error "forced verify failure"}
    set report [lindex $args [expr {[lsearch -exact $args -report] + 1}]]
    close [open $report w]
}
proc globalNetConnect {net args} {lappend ::connections $net}
proc applyGlobalNets {} {
    if {$::mode eq "pg_error"} {error "forced PG failure"}
    if {$::connections ne {VDD VSS}} {error "both rails must be mapped"}
}
''' + "\n".join(module.build_welltap_tcl("sky130_fd_sc_hd__tapvpwrvgnd_1", 14.0, "VDD", "VSS")) + '''
if {$fixed != 2} {error "both taps must be fixed"}
puts CONTINUED
''')
            result = subprocess.run(["tclsh", str(script), mode], capture_output=True, text=True)
            report = Path(temp) / "welltap_instances.rpt"
            return result, report.read_text() if report.exists() else ""

    def test_success_records_fixed_taps_and_connects_both_rails(self):
        for path in RUNNERS:
            with self.subTest(runner=path):
                result, report = self.run_block(load_runner(path), "ok")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("CONTINUED", result.stdout)
                self.assertIn("Instances: 2", report)
                self.assertIn("fixed", report)

    def test_tool_failures_and_zero_taps_stop_the_flow(self):
        for path in RUNNERS:
            for mode in ("missing", "insert_error", "empty", "verify_error", "pg_error"):
                with self.subTest(runner=path, mode=mode):
                    result, _ = self.run_block(load_runner(path), mode)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("ERROR: physical welltap insertion failed", result.stdout)
                    self.assertNotIn("CONTINUED", result.stdout)
