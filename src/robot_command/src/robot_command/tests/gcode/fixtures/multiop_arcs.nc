%
(multiop_arcs_test - synthetic test file, not CAM output)
(three operations, tool changes between them, arcs G2/G3 with incremental I J, helical ramp)
G90 G54 G17 G40 G80 G94 G91.1 G49
G20 (Inch)
G30

N10 (Op1 line pass)
T10 G43 H10 M6
S24000 M3
G0 X-7.4 Y-0.9
G0 Z0.6
G0 Z0.2
G1 Z0. F100.
G1 X-5.2 F200.
G1 Z0.2 F100.
G0 Z0.6
M5

N20 (Op2 circle pocket - helical ramp then two circles)
T11 G43 H11 M6
S18000 M3
G0 X-5.7 Y-1.6
G0 Z0.6
G0 Z0.1
G3 X-5.7 Y-1.6 Z0.05 I-0.3 J0. F60.
G3 X-5.7 Y-1.6 Z0. I-0.3 J0.
G3 X-5.7 Y-1.6 I-0.3 J0. F150.
G1 X-5.5
G3 X-5.5 Y-1.6 I-0.5 J0.
G1 Z0.2 F100.
G0 Z0.6
M5

N30 (Op3 rounded rectangle contour)
T10 G43 H10 M6
S24000 M3
G0 X-7.3 Y-1.3
G0 Z0.6
G0 Z0.2
G1 Z0. F100.
G1 X-6.6 F200.
G2 X-6.5 Y-1.4 I0. J-0.1
G1 Y-1.9
G2 X-6.6 Y-2.0 I-0.1 J0.
G1 X-7.3
G2 X-7.4 Y-1.9 I0. J0.1
G1 Y-1.4
G2 X-7.3 Y-1.3 I0.1 J0.
G1 Z0.2 F100.
G0 Z0.6
M5
G30
M30
%
