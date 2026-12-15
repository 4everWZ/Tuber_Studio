// Each station specifies arc length, pitch from vertical, yaw from aft (degrees)
// and layer 01 points at -1, -1/3, 0, 1/3, 1 of its half span. Wide rows add
// landmarks at -2/3 and 2/3. The belly profile is [y, x, half width].
// A two-value entry is an unskewed cross section given by its centre in layer 01.
// Negative distance covers the part of the root hidden inside the dress.
// Stance legs are ordered from screen left to right. Angles are outward
// from forward in degrees. Support is the share of the pose carried by each leg.
const q = {
  neck: [819, 965],
  chest: 1095,
  waist: 1210,
  skirtEnd: 1725,
  sole: 2146,
  skirtWidth: 485,
  amplitude: 1,
  stance: {
    split: 796, bridge: 17, thigh: 1710, knee: 1810, ankle: 1964, cut: 1984, feather: 4,
    footLength: 154, footRadius: 80, elevation: 0.28,
    shoe: {
      welt: 27, toeHeight: 52, cup: 118, rearWidth: 0.89, line: 4,
      // Cross sections of the exposed sock: half width, height above ground,
      // distance forward. The last two describe the curved toe opening.
      opening: [[67, 146, 0], [68, 124, 0], [66, 100, 17], [61, 95, 40], [53, 83, 62], [37, 76, 76], [0, 69, 85]],
      strap: [70, 117, 23, 0.30, 18],
      trim: { center: [60, 83, 43], samples: [[626, 2033], [966, 2033]], bow: true },
      lining: ['#b5a1d1', '#e9ddf1', '#fff7fd', '#fff8fc', '#fcf5fc', '#fbf3fc', '#f7ebfc', '#e8d7f3', '#b59acf'],
      patent: ['#171637', '#434e9a', '#24245b', '#343d88', '#3b4596', '#292c72', '#141534'],
      sparkle: 1,
    },
    legs: [
      { hipX: 707, kneeX: 691, heelX: 686, plantX: 680, turnout: 14, support: 0.5 },
      { hipX: 900, kneeX: 904, heelX: 906, plantX: 923, turnout: 14, support: 0.5 },
    ],
  },
  tail: {
    pelvis: [819, 1370],
    halfSpan: 615,
    sweep: 0.177,
    belly: {
      sample: [1033, 1903],
      notch: [1336, 2033],
      profile: [
        [1560, 1000, 57], [1690, 1049, 76], [1800, 1084, 95],
        [1880, 1120, 99], [1950, 1208, 106], [1980, 1287, 88],
        [2010, 1324, 68], [2040, 1336, 78], [2086, 1336, 140],
      ],
    },
    peduncle: 830,
    bank: 0,
    occlusion: {
      x: 1097, spacing: 10, above: 12, below: 19,
      y: [1989, 1978, 1969, 1963, 1955, 1949, 1943, 1939, 1936, 1934, 1932, 1930, 1929, 1929, 1929],
    },
    groundInset: 40,
    amplitude: 1,
    sections: [
      [-160, 44, 0, [913, 1210]],
      [0, 44, 0, [928, 1340]],
      [210, 48, 0, [991, 1515]],
      [448, 50, 0, [511, 1685, 870, 1685, 1049, 1685, 1228, 1685, 1587, 1685]],
      [620, 48, 0, [655, 1817, 805, 1813, 925, 1811, 1082, 1807, 1224, 1798, 1400, 1760, 1575, 1748]],
      [740, 51, 0, [752, 1900, 904, 1956, 1005, 1956, 1148, 1911, 1238, 1898, 1425, 1824, 1595, 1805]],
      [797, 54, 0, [838, 1994, 990, 2013, 1098, 1999, 1196, 1946, 1278, 1940, 1440, 1853, 1620, 1846]],
      [830, 55, 0, [896, 2033, 1038, 2029, 1141, 2016, 1231, 1964, 1329, 1954, 1470, 1878, 1633, 1874]],
      [938, 55, 0, [977, 2062, 1093, 2043, 1166, 2025, 1298, 1981, 1397, 1971, 1493, 1946, 1649, 1932]],
      [1038, 55, 0, [1017, 2078, 1137, 2055, 1229, 2043, 1342, 2041, 1435, 2030, 1528, 2022, 1640, 2012]],
      [1178, 55, 0, [1034, 2112, 1132, 2113, 1240, 2106, 1338, 2101, 1434, 2107, 1533, 2098, 1632, 2087]],
      [1200, 55, 0, [1034, 2130, 1132, 2128, 1240, 2124, 1338, 2116, 1434, 2120, 1533, 2117, 1632, 2105]],
    ],
  },
};

const mature = {
  neck: [707, 475],
  chest: 650,
  waist: 902,
  skirtEnd: 1616,
  sole: 2412,
  skirtWidth: 432,
  amplitude: 1.12,
  stance: {
    split: 676, bridge: 48, thigh: 1588, knee: 1730, ankle: 2170, cut: 2194, feather: 8,
    footLength: 185, footRadius: 54, elevation: 0.43,
    shoe: {
      welt: 19, toeHeight: 47, cup: 136, rearWidth: 0.74, line: 2.6,
      opening: [[34, 177, 0], [33, 141, 0], [33, 129, 20], [36, 99, 70], [38, 78, 112], [34, 67, 119], [24, 61, 121], [0, 59, 122]],
      strap: [43, 145, 22, 0.32, 17],
      trim: { center: [36, 113, 50], samples: [[515, 2253], [821, 2253]], bow: false },
      lining: ['#ce8f89', '#f8d5ce', '#faded7', '#fddfd8', '#ffdfd6', '#fbdcd6', '#fcded6', '#fbdcd5', '#f2c5bb', '#d78d8a'],
      patent: ['#14152f', '#47578c', '#232a52', '#363c6e', '#3b457c', '#2e3466', '#141534'],
      sparkle: 0.58,
    },
    legs: [
      { hipX: 613, kneeX: 571, heelX: 548, plantX: 539, turnout: 10, support: 0.36 },
      { hipX: 791, kneeX: 803, heelX: 788, plantX: 764, turnout: 8, support: 0.64 },
    ],
  },
  tail: {
    pelvis: [707, 1300],
    halfSpan: 433,
    // The feet are planted slightly left of the pelvis. Aft projects into
    // the gap between them. The tail trails the pelvis when she turns.
    followPelvis: 0.225,
    sweep: 0.109,
    peduncle: 1070,
    bank: 0,
    groundInset: 38,
    amplitude: 0.84,
    // Atlas y, left edge, highlight and right edge of the ventral surface.
    // The source is seen obliquely: its near lobe occludes the end of the
    // pale peduncle. In the frontal bind it ends at the fork between lobes.
    ventral: {
      sample: [1002, 2090],
      profile: [
        [1800, 735, 860, 958], [1900, 835, 926, 996],
        [1990, 917, 986, 1039], [2043, 962, 1020, 1076],
        [2078, 978, 1042, 1103], [2102, 981, 1059, 1119],
        [2128, 991, 1077, 1138], [2155, 1043, 1096, 1143],
        [2182, 1090, 1113, 1140], [2205, 1119, 1121, 1124],
      ],
    },
    sections: [
      [-130, 21, 0, [732, 1170]],
      [0, 21, 0, [735, 1300]],
      [260, 31, -2, [774, 1540]],
      [500, 42, -4, [852, 1760]],
      [740, 46, -4, [932, 1910]],
      // Keep u=0 on the painted caudal ridge right through the notch.
      [930, 44, -3, [613, 2055, 865, 2031, 1002, 2015, 1138, 1998, 1459, 1988]],
      [1070, 53, -2, [670, 2128, 914, 2096, 1044, 2078, 1174, 2061, 1532, 2034]],
      [1170, 60, -1, [715, 2191, 938, 2150, 1077, 2128, 1218, 2103, 1574, 2070]],
      [1344, 60, 0, [744, 2267, 988, 2225, 1121, 2205, 1282, 2184, 1606, 2167]],
      [1516, 60, 0, [756, 2331, 1002, 2297, 1121, 2290, 1282, 2273, 1600, 2237]],
      [1550, 60, 0, [756, 2350, 1002, 2315, 1121, 2308, 1282, 2291, 1600, 2255]],
    ],
  },
};

export const qBodyRig = Object.freeze(q);
export const matureBodyRig = Object.freeze(mature);
