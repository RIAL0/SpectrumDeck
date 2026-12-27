#!/bin/bash
# Run every test, split over the four cores (about 10 s on the CM5).
cd "$(dirname "$0")"; export OPENBLAS_NUM_THREADS=1 QT_QPA_PLATFORM=offscreen; T=tests.test_spectrumdeck; r=0; pids=()
for k in "$T.Demods.test_ctcss_tones_0" "$T.Demods.test_ctcss_tones_1" "$T.Demods.test_ctcss_tones_2 $T.Lists $T.Measures $T.Scanner $T.ScanNext $T.Flights $T.Pixels $T.Logs $T.Window $T.Power $T.Recording $T.AirSea $T.Maps $T.GpsText $T.Orbits $T.MorseCode $T.SoundPictures $T.WeatherPass" \
         "$T.Demods.test_ctcss_tones_3 $T.Decoders $T.Devices $T.Restarting $T.MeshCore $T.Unknown $T.MonitorMode $T.Names" "$T.Finds $T.SignalColours $T.Abroad $T.Widths $T.RdsText $T.Sorting $T.HistoryTest $T.RecordingComments $T.Sky $T.AlertTest $T.BackupTest $T.SystemTest $T.Themes $T.WithoutBoard $T.Sound $T.Closing $T.Installer $T.OnAMac"; do "${PYTHON:-python3}" -m unittest $k & pids+=($!); done
for p in "${pids[@]}"; do wait $p || r=1; done
"${PYTHON:-python3}" -m unittest -k nfm -k _am -k wfm -k ssb -k false -k continuous $T.Demods || r=1
[ $r = 0 ] && echo "ALL PASSED" || echo "FAILED"; exit $r
