Module warptap_sib {
    ScanInPort SI;
    SelectPort SEL;
    ScanOutPort SO { Source SR; }
    ScanInterface client { Port SI; Port SEL; Port SO; }

    ScanInPort fromSO;
    ScanOutPort toSI { Source SI; }
    // Structural (topology-level) select signal only -- see module docstring's
    // "real, deliberate scope boundary" note: does not re-encode
    // rtl/sib_cell.v's real po & shift_ff & select update-latch-commit timing.
    LogicSignal toSelSignal { SR & SEL; }
    ToSelectPort toSEL { Source toSelSignal; }
    ScanInterface host { Port fromSO; Port toSI; Port toSEL; }

    ScanRegister SR { ScanInSource SIBmux; CaptureSource SR; ResetValue 1'b0; }
    ScanMux SIBmux SelectedBy SR { 1'b0 : SI; 1'b1 : fromSO; }
}

Module warptap_instr_mbist1_test_mode {
    // DataOutPort DO drives real host port bit(s): mbist1_test_mode[0]
    DataOutPort DO[0:0] { Source DR[0:0]; }
    ScanInPort SI;
    ScanOutPort SO { Source SR; }

    ScanRegister SR[0:0] {
        ScanInSource SI;
        CaptureSource SR[0:0];  // self-capture: mirrors instrument_write.v's
                                   // own shift_ff <= po read-back-what-was-
                                   // last-committed behavior
        ResetValue 1'b0;
    }
    DataRegister DR[0:0] {
        WriteDataSource SR[0:0];
        WriteEnSource 1'b1;  // rtl/instrument_write.v commits unconditionally
                              // once selected -- see rtl/instrument_write.v's
                              // own module docstring for the real select gate.
        ResetValue 1'b0;
    }
}

Module warptap_instr_mbist1_bist_start {
    // DataOutPort DO drives real host port bit(s): mbist1_bist_start[0]
    DataOutPort DO[0:0] { Source DR[0:0]; }
    ScanInPort SI;
    ScanOutPort SO { Source SR; }

    ScanRegister SR[0:0] {
        ScanInSource SI;
        CaptureSource SR[0:0];  // self-capture: mirrors instrument_write.v's
                                   // own shift_ff <= po read-back-what-was-
                                   // last-committed behavior
        ResetValue 1'b0;
    }
    DataRegister DR[0:0] {
        WriteDataSource SR[0:0];
        WriteEnSource 1'b1;  // rtl/instrument_write.v commits unconditionally
                              // once selected -- see rtl/instrument_write.v's
                              // own module docstring for the real select gate.
        ResetValue 1'b0;
    }
}

Module warptap_instr_mbist1_bist_done {
    ScanInPort SI;
    ScanOutPort SO { Source DR; }

    // CaptureSource fans out from real host port bit(s): mbist1_bist_done[0]
    ScanRegister DR[0:0] {
        ScanInSource SI;
        CaptureSource DR[0:0];
        ResetValue 1'b0;
    }
}

Module warptap_instr_mbist1_bist_fail {
    ScanInPort SI;
    ScanOutPort SO { Source DR; }

    // CaptureSource fans out from real host port bit(s): mbist1_bist_fail[0]
    ScanRegister DR[0:0] {
        ScanInSource SI;
        CaptureSource DR[0:0];
        ResetValue 1'b0;
    }
}

Module warptap_instr_mbist1_prog_en {
    // DataOutPort DO drives real host port bit(s): mbist1_prog_en[0]
    DataOutPort DO[0:0] { Source DR[0:0]; }
    ScanInPort SI;
    ScanOutPort SO { Source SR; }

    ScanRegister SR[0:0] {
        ScanInSource SI;
        CaptureSource SR[0:0];  // self-capture: mirrors instrument_write.v's
                                   // own shift_ff <= po read-back-what-was-
                                   // last-committed behavior
        ResetValue 1'b0;
    }
    DataRegister DR[0:0] {
        WriteDataSource SR[0:0];
        WriteEnSource 1'b1;  // rtl/instrument_write.v commits unconditionally
                              // once selected -- see rtl/instrument_write.v's
                              // own module docstring for the real select gate.
        ResetValue 1'b0;
    }
}

Module warptap_instr_mbist1_prog_data {
    // DataOutPort DO drives real host port bit(s): mbist1_prog_data[0], mbist1_prog_data[1], mbist1_prog_data[2], mbist1_prog_data[3], mbist1_prog_data[4], mbist1_prog_data[5], mbist1_prog_data[6], mbist1_prog_data[7], mbist1_prog_data[8], mbist1_prog_data[9], mbist1_prog_data[10], mbist1_prog_data[11], mbist1_prog_data[12], mbist1_prog_data[13], mbist1_prog_data[14], mbist1_prog_data[15], mbist1_prog_data[16], mbist1_prog_data[17], mbist1_prog_data[18], mbist1_prog_data[19], mbist1_prog_data[20], mbist1_prog_data[21], mbist1_prog_data[22], mbist1_prog_data[23], mbist1_prog_data[24], mbist1_prog_data[25], mbist1_prog_data[26], mbist1_prog_data[27], mbist1_prog_data[28], mbist1_prog_data[29], mbist1_prog_data[30], mbist1_prog_data[31], mbist1_prog_data[32], mbist1_prog_data[33], mbist1_prog_data[34], mbist1_prog_data[35], mbist1_prog_data[36], mbist1_prog_data[37], mbist1_prog_data[38], mbist1_prog_data[39], mbist1_prog_data[40], mbist1_prog_data[41], mbist1_prog_data[42], mbist1_prog_data[43], mbist1_prog_data[44], mbist1_prog_data[45], mbist1_prog_data[46], mbist1_prog_data[47], mbist1_prog_data[48], mbist1_prog_data[49], mbist1_prog_data[50], mbist1_prog_data[51], mbist1_prog_data[52], mbist1_prog_data[53], mbist1_prog_data[54], mbist1_prog_data[55], mbist1_prog_data[56], mbist1_prog_data[57], mbist1_prog_data[58], mbist1_prog_data[59], mbist1_prog_data[60], mbist1_prog_data[61], mbist1_prog_data[62], mbist1_prog_data[63], mbist1_prog_data[64], mbist1_prog_data[65], mbist1_prog_data[66], mbist1_prog_data[67], mbist1_prog_data[68], mbist1_prog_data[69], mbist1_prog_data[70], mbist1_prog_data[71], mbist1_prog_data[72], mbist1_prog_data[73], mbist1_prog_data[74], mbist1_prog_data[75], mbist1_prog_data[76], mbist1_prog_data[77], mbist1_prog_data[78], mbist1_prog_data[79], mbist1_prog_data[80], mbist1_prog_data[81], mbist1_prog_data[82], mbist1_prog_data[83], mbist1_prog_data[84], mbist1_prog_data[85], mbist1_prog_data[86], mbist1_prog_data[87], mbist1_prog_data[88], mbist1_prog_data[89], mbist1_prog_data[90], mbist1_prog_data[91], mbist1_prog_data[92], mbist1_prog_data[93], mbist1_prog_data[94], mbist1_prog_data[95], mbist1_prog_data[96], mbist1_prog_data[97], mbist1_prog_data[98], mbist1_prog_data[99], mbist1_prog_data[100], mbist1_prog_data[101], mbist1_prog_data[102], mbist1_prog_data[103], mbist1_prog_data[104], mbist1_prog_data[105]
    DataOutPort DO[105:0] { Source DR[105:0]; }
    ScanInPort SI;
    ScanOutPort SO { Source SR[105]; }

    ScanRegister SR[0:105] {
        ScanInSource SI;
        CaptureSource SR[0:105];  // self-capture: mirrors instrument_write.v's
                                   // own shift_ff <= po read-back-what-was-
                                   // last-committed behavior
        ResetValue 106'b0;
    }
    DataRegister DR[105:0] {
        WriteDataSource SR[105:0];
        WriteEnSource 1'b1;  // rtl/instrument_write.v commits unconditionally
                              // once selected -- see rtl/instrument_write.v's
                              // own module docstring for the real select gate.
        ResetValue 106'b0;
    }
}

Module warptap_instr_mbist1_prog_background {
    // DataOutPort DO drives real host port bit(s): mbist1_prog_background[0], mbist1_prog_background[1], mbist1_prog_background[2], mbist1_prog_background[3], mbist1_prog_background[4], mbist1_prog_background[5], mbist1_prog_background[6], mbist1_prog_background[7]
    DataOutPort DO[7:0] { Source DR[7:0]; }
    ScanInPort SI;
    ScanOutPort SO { Source SR[7]; }

    ScanRegister SR[0:7] {
        ScanInSource SI;
        CaptureSource SR[0:7];  // self-capture: mirrors instrument_write.v's
                                   // own shift_ff <= po read-back-what-was-
                                   // last-committed behavior
        ResetValue 8'b0;
    }
    DataRegister DR[7:0] {
        WriteDataSource SR[7:0];
        WriteEnSource 1'b1;  // rtl/instrument_write.v commits unconditionally
                              // once selected -- see rtl/instrument_write.v's
                              // own module docstring for the real select gate.
        ResetValue 8'b0;
    }
}

Module warptap_instr_mbist1_prog_pause_cycles {
    // DataOutPort DO drives real host port bit(s): mbist1_prog_pause_cycles[0], mbist1_prog_pause_cycles[1], mbist1_prog_pause_cycles[2], mbist1_prog_pause_cycles[3], mbist1_prog_pause_cycles[4], mbist1_prog_pause_cycles[5], mbist1_prog_pause_cycles[6], mbist1_prog_pause_cycles[7]
    DataOutPort DO[7:0] { Source DR[7:0]; }
    ScanInPort SI;
    ScanOutPort SO { Source SR[7]; }

    ScanRegister SR[0:7] {
        ScanInSource SI;
        CaptureSource SR[0:7];  // self-capture: mirrors instrument_write.v's
                                   // own shift_ff <= po read-back-what-was-
                                   // last-committed behavior
        ResetValue 8'b0;
    }
    DataRegister DR[7:0] {
        WriteDataSource SR[7:0];
        WriteEnSource 1'b1;  // rtl/instrument_write.v commits unconditionally
                              // once selected -- see rtl/instrument_write.v's
                              // own module docstring for the real select gate.
        ResetValue 8'b0;
    }
}

Module warptap_instr_mbist1_bist_pausing {
    ScanInPort SI;
    ScanOutPort SO { Source DR; }

    // CaptureSource fans out from real host port bit(s): mbist1_bist_pausing[0]
    ScanRegister DR[0:0] {
        ScanInSource SI;
        CaptureSource DR[0:0];
        ResetValue 1'b0;
    }
}

Module warptap_instr_mbist2_test_mode {
    // DataOutPort DO drives real host port bit(s): mbist2_test_mode[0]
    DataOutPort DO[0:0] { Source DR[0:0]; }
    ScanInPort SI;
    ScanOutPort SO { Source SR; }

    ScanRegister SR[0:0] {
        ScanInSource SI;
        CaptureSource SR[0:0];  // self-capture: mirrors instrument_write.v's
                                   // own shift_ff <= po read-back-what-was-
                                   // last-committed behavior
        ResetValue 1'b0;
    }
    DataRegister DR[0:0] {
        WriteDataSource SR[0:0];
        WriteEnSource 1'b1;  // rtl/instrument_write.v commits unconditionally
                              // once selected -- see rtl/instrument_write.v's
                              // own module docstring for the real select gate.
        ResetValue 1'b0;
    }
}

Module warptap_instr_mbist2_bist_start {
    // DataOutPort DO drives real host port bit(s): mbist2_bist_start[0]
    DataOutPort DO[0:0] { Source DR[0:0]; }
    ScanInPort SI;
    ScanOutPort SO { Source SR; }

    ScanRegister SR[0:0] {
        ScanInSource SI;
        CaptureSource SR[0:0];  // self-capture: mirrors instrument_write.v's
                                   // own shift_ff <= po read-back-what-was-
                                   // last-committed behavior
        ResetValue 1'b0;
    }
    DataRegister DR[0:0] {
        WriteDataSource SR[0:0];
        WriteEnSource 1'b1;  // rtl/instrument_write.v commits unconditionally
                              // once selected -- see rtl/instrument_write.v's
                              // own module docstring for the real select gate.
        ResetValue 1'b0;
    }
}

Module warptap_instr_mbist2_bist_done {
    ScanInPort SI;
    ScanOutPort SO { Source DR; }

    // CaptureSource fans out from real host port bit(s): mbist2_bist_done[0]
    ScanRegister DR[0:0] {
        ScanInSource SI;
        CaptureSource DR[0:0];
        ResetValue 1'b0;
    }
}

Module warptap_instr_mbist2_bist_fail {
    ScanInPort SI;
    ScanOutPort SO { Source DR; }

    // CaptureSource fans out from real host port bit(s): mbist2_bist_fail[0]
    ScanRegister DR[0:0] {
        ScanInSource SI;
        CaptureSource DR[0:0];
        ResetValue 1'b0;
    }
}

Module chip_mbist {
    ClockPort clk;
    Instance warptap_sib_mbist1 Of warptap_sib { InputPort fromSO = warptap_sib_mbist1_bist_pausing.SO; }
    Instance warptap_sib_mbist1_test_mode Of warptap_sib { InputPort SI = warptap_sib_mbist1.toSI; InputPort fromSO = warptap_instr_mbist1_test_mode.SO; }
    Instance warptap_instr_mbist1_test_mode Of warptap_instr_mbist1_test_mode { InputPort SI = warptap_sib_mbist1_test_mode.toSI; }
    Instance warptap_sib_mbist1_bist_start Of warptap_sib { InputPort SI = warptap_sib_mbist1_test_mode.SO; InputPort fromSO = warptap_instr_mbist1_bist_start.SO; }
    Instance warptap_instr_mbist1_bist_start Of warptap_instr_mbist1_bist_start { InputPort SI = warptap_sib_mbist1_bist_start.toSI; }
    Instance warptap_sib_mbist1_bist_done Of warptap_sib { InputPort SI = warptap_sib_mbist1_bist_start.SO; InputPort fromSO = warptap_instr_mbist1_bist_done.SO; }
    Instance warptap_instr_mbist1_bist_done Of warptap_instr_mbist1_bist_done { InputPort SI = warptap_sib_mbist1_bist_done.toSI; }
    Instance warptap_sib_mbist1_bist_fail Of warptap_sib { InputPort SI = warptap_sib_mbist1_bist_done.SO; InputPort fromSO = warptap_instr_mbist1_bist_fail.SO; }
    Instance warptap_instr_mbist1_bist_fail Of warptap_instr_mbist1_bist_fail { InputPort SI = warptap_sib_mbist1_bist_fail.toSI; }
    Instance warptap_sib_mbist1_prog_en Of warptap_sib { InputPort SI = warptap_sib_mbist1_bist_fail.SO; InputPort fromSO = warptap_instr_mbist1_prog_en.SO; }
    Instance warptap_instr_mbist1_prog_en Of warptap_instr_mbist1_prog_en { InputPort SI = warptap_sib_mbist1_prog_en.toSI; }
    Instance warptap_sib_mbist1_prog_data Of warptap_sib { InputPort SI = warptap_sib_mbist1_prog_en.SO; InputPort fromSO = warptap_instr_mbist1_prog_data.SO; }
    Instance warptap_instr_mbist1_prog_data Of warptap_instr_mbist1_prog_data { InputPort SI = warptap_sib_mbist1_prog_data.toSI; }
    Instance warptap_sib_mbist1_prog_background Of warptap_sib { InputPort SI = warptap_sib_mbist1_prog_data.SO; InputPort fromSO = warptap_instr_mbist1_prog_background.SO; }
    Instance warptap_instr_mbist1_prog_background Of warptap_instr_mbist1_prog_background { InputPort SI = warptap_sib_mbist1_prog_background.toSI; }
    Instance warptap_sib_mbist1_prog_pause_cycles Of warptap_sib { InputPort SI = warptap_sib_mbist1_prog_background.SO; InputPort fromSO = warptap_instr_mbist1_prog_pause_cycles.SO; }
    Instance warptap_instr_mbist1_prog_pause_cycles Of warptap_instr_mbist1_prog_pause_cycles { InputPort SI = warptap_sib_mbist1_prog_pause_cycles.toSI; }
    Instance warptap_sib_mbist1_bist_pausing Of warptap_sib { InputPort SI = warptap_sib_mbist1_prog_pause_cycles.SO; InputPort fromSO = warptap_instr_mbist1_bist_pausing.SO; }
    Instance warptap_instr_mbist1_bist_pausing Of warptap_instr_mbist1_bist_pausing { InputPort SI = warptap_sib_mbist1_bist_pausing.toSI; }
    Instance warptap_sib_mbist2 Of warptap_sib { InputPort fromSO = warptap_sib_mbist2_bist_fail.SO; }
    Instance warptap_sib_mbist2_test_mode Of warptap_sib { InputPort SI = warptap_sib_mbist2.toSI; InputPort fromSO = warptap_instr_mbist2_test_mode.SO; }
    Instance warptap_instr_mbist2_test_mode Of warptap_instr_mbist2_test_mode { InputPort SI = warptap_sib_mbist2_test_mode.toSI; }
    Instance warptap_sib_mbist2_bist_start Of warptap_sib { InputPort SI = warptap_sib_mbist2_test_mode.SO; InputPort fromSO = warptap_instr_mbist2_bist_start.SO; }
    Instance warptap_instr_mbist2_bist_start Of warptap_instr_mbist2_bist_start { InputPort SI = warptap_sib_mbist2_bist_start.toSI; }
    Instance warptap_sib_mbist2_bist_done Of warptap_sib { InputPort SI = warptap_sib_mbist2_bist_start.SO; InputPort fromSO = warptap_instr_mbist2_bist_done.SO; }
    Instance warptap_instr_mbist2_bist_done Of warptap_instr_mbist2_bist_done { InputPort SI = warptap_sib_mbist2_bist_done.toSI; }
    Instance warptap_sib_mbist2_bist_fail Of warptap_sib { InputPort SI = warptap_sib_mbist2_bist_done.SO; InputPort fromSO = warptap_instr_mbist2_bist_fail.SO; }
    Instance warptap_instr_mbist2_bist_fail Of warptap_instr_mbist2_bist_fail { InputPort SI = warptap_sib_mbist2_bist_fail.toSI; }

    AccessLink warptap_tap Of STD_1149_1_2001 {
        BSDLEntity chip_mbist;
        IJTAG_ACCESS { ScanInterface {
            warptap_sib_mbist1.client;
            warptap_sib_mbist2.client;
        } }
    }
}
