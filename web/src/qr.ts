/**
 * A QR code for one short link: byte mode, error level L, versions 1 to 5, which each hold a single
 * block. That is at most 106 bytes, and a pairing link is about half of it, so the general tables
 * a library would bring are left out.
 */

/** Data codewords and error-correction codewords, by version. */
const SIZES: [data: number, ecc: number][] = [[19, 7], [34, 10], [55, 15], [80, 20], [108, 26]];

function multiply(x: number, y: number): number {
  let z = 0;
  for (let i = 7; i >= 0; i--) {
    z = (z << 1) ^ ((z >>> 7) * 0x11d);
    z ^= ((y >>> i) & 1) * x;
  }
  return z;
}

/** Reed-Solomon remainder of the data over GF(2^8). */
function correction(data: number[], degree: number): number[] {
  const divisor = Array<number>(degree).fill(0);
  divisor[degree - 1] = 1;
  let root = 1;
  for (let i = 0; i < degree; i++) {
    for (let j = 0; j < degree; j++) divisor[j] = multiply(divisor[j] ?? 0, root) ^ (divisor[j + 1] ?? 0);
    root = multiply(root, 2);
  }
  const rest = Array<number>(degree).fill(0);
  for (const byte of data) {
    const factor = byte ^ (rest.shift() ?? 0);
    rest.push(0);
    divisor.forEach((c, i) => (rest[i] = (rest[i] ?? 0) ^ multiply(c, factor)));
  }
  return rest;
}

const MASKS: ((x: number, y: number) => boolean)[] = [
  (x, y) => (x + y) % 2 === 0,
  (_x, y) => y % 2 === 0,
  (x) => x % 3 === 0,
  (x, y) => (x + y) % 3 === 0,
  (x, y) => (Math.floor(x / 3) + Math.floor(y / 2)) % 2 === 0,
  (x, y) => ((x * y) % 2) + ((x * y) % 3) === 0,
  (x, y) => (((x * y) % 2) + ((x * y) % 3)) % 2 === 0,
  (x, y) => (((x + y) % 2) + ((x * y) % 3)) % 2 === 0,
];

/** Rows of dark (true) and light modules, without the quiet border. Null when the text does not fit. */
export function qr(text: string): boolean[][] | null {
  const bytes = [...new TextEncoder().encode(text)];
  const index = SIZES.findIndex(([data]) => bytes.length <= data - 2);
  const size = SIZES[index];
  if (!size) return null;
  const [capacity, ecc] = size;

  const bits: number[] = [];
  const push = (value: number, length: number) => {
    for (let i = length - 1; i >= 0; i--) bits.push((value >>> i) & 1);
  };
  push(4, 4);
  push(bytes.length, 8);
  for (const byte of bytes) push(byte, 8);
  push(0, 4);
  const data: number[] = [];
  for (let i = 0; i < bits.length; i += 8) data.push(parseInt(bits.slice(i, i + 8).join(""), 2));
  for (let pad = 0xec; data.length < capacity; pad ^= 0xec ^ 0x11) data.push(pad);
  const words = [...data, ...correction(data, ecc)];

  const width = 21 + index * 4;
  const dark = Array.from({ length: width }, () => Array<boolean>(width).fill(false));
  const fixed = Array.from({ length: width }, () => Array<boolean>(width).fill(false));
  const set = (x: number, y: number, on: boolean) => {
    const row = dark[y];
    const held = fixed[y];
    if (!row || !held || x < 0 || x >= width) return;
    row[x] = on;
    held[x] = true;
  };
  for (let i = 0; i < width; i++) {
    set(6, i, i % 2 === 0);
    set(i, 6, i % 2 === 0);
  }
  for (const [cx, cy] of [[3, 3], [width - 4, 3], [3, width - 4]] as const) {
    for (let dy = -4; dy <= 4; dy++) {
      for (let dx = -4; dx <= 4; dx++) {
        const far = Math.max(Math.abs(dx), Math.abs(dy));
        set(cx + dx, cy + dy, far !== 2 && far !== 4);
      }
    }
  }
  if (index > 0) {
    const at = width - 7;
    for (let dy = -2; dy <= 2; dy++) for (let dx = -2; dx <= 2; dx++) set(at + dx, at + dy, Math.max(Math.abs(dx), Math.abs(dy)) !== 1);
  }
  const format = (mask: number) => {
    const level = (1 << 3) | mask;
    let rest = level;
    for (let i = 0; i < 10; i++) rest = (rest << 1) ^ ((rest >>> 9) * 0x537);
    const value = ((level << 10) | rest) ^ 0x5412;
    const bit = (i: number) => ((value >>> i) & 1) === 1;
    for (let i = 0; i <= 5; i++) set(8, i, bit(i));
    set(8, 7, bit(6));
    set(8, 8, bit(7));
    set(7, 8, bit(8));
    for (let i = 9; i < 15; i++) set(14 - i, 8, bit(i));
    for (let i = 0; i < 8; i++) set(width - 1 - i, 8, bit(i));
    for (let i = 8; i < 15; i++) set(8, width - 15 + i, bit(i));
    set(8, width - 8, true);
  };
  format(0);

  let next = 0;
  for (let right = width - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    for (let step = 0; step < width; step++) {
      for (const x of [right, right - 1]) {
        const y = ((right + 1) & 2) === 0 ? width - 1 - step : step;
        if (fixed[y]?.[x]) continue;
        const word = words[next >>> 3] ?? 0;
        const row = dark[y];
        if (row) row[x] = ((word >>> (7 - (next & 7))) & 1) === 1;
        next++;
      }
    }
  }

  const flip = (mask: number) => {
    const rule = MASKS[mask];
    dark.forEach((row, y) => row.forEach((on, x) => {
      if (!fixed[y]?.[x] && rule?.(x, y)) row[x] = !on;
    }));
  };
  let best = 0;
  let least = Infinity;
  for (let mask = 0; mask < 8; mask++) {
    flip(mask);
    format(mask);
    const cost = penalty(dark);
    if (cost < least) [best, least] = [mask, cost];
    flip(mask);
  }
  flip(best);
  format(best);
  return dark;
}

/** Long runs, solid squares and an uneven balance make a code harder to read. */
function penalty(dark: boolean[][]): number {
  const width = dark.length;
  const at = (x: number, y: number) => dark[y]?.[x] ?? false;
  let cost = 0;
  let on = 0;
  for (let a = 0; a < width; a++) {
    for (const read of [(b: number) => at(b, a), (b: number) => at(a, b)]) {
      let run = 1;
      for (let b = 1; b <= width; b++) {
        if (b < width && read(b) === read(b - 1)) run++;
        else {
          if (run >= 5) cost += run - 2;
          run = 1;
        }
      }
    }
    for (let b = 0; b < width; b++) {
      if (at(a, b)) on++;
      if (a + 1 < width && b + 1 < width && at(a, b) === at(a + 1, b) && at(a, b) === at(a, b + 1) && at(a, b) === at(a + 1, b + 1)) cost += 3;
    }
  }
  return cost + Math.floor(Math.abs((on * 20) / (width * width) - 10)) * 10;
}
