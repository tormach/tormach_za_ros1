// Test oracle: use the actual controller header, not a second formula in tests.
#include <trajectory_interface/quintic_spline_segment.h>
#include <iomanip>
#include <iostream>

int main()
{
  using Segment = trajectory_interface::QuinticSplineSegment<double>;
  int first, last;
  double t0, t1, p0, v0, a0, p1, v1, a1, t;
  std::cout << std::setprecision(17);
  while (std::cin >> first >> last >> t0 >> t1 >> p0 >> v0 >> a0 >> p1 >> v1 >>
         a1 >> t)
  {
    Segment::State a, b, out;
    a.position = { p0 };
    b.position = { p1 };
    if (first >= 1)
      a.velocity = { v0 };
    if (last >= 1)
      b.velocity = { v1 };
    if (first >= 2)
      a.acceleration = { a0 };
    if (last >= 2)
      b.acceleration = { a1 };
    Segment segment(t0, a, t1, b);
    segment.sample(t, out);
    std::cout << out.position[0] << ' ' << out.velocity[0] << ' '
              << out.acceleration[0] << '\n';
  }
}
