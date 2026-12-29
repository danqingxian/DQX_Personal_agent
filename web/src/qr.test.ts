import { expect, it } from "vitest";
import { qr } from "./qr";

const draw = (text: string) => (qr(text) ?? []).map((row) => row.map((on) => (on ? "#" : ".")).join(""));

it("draws a code that a camera reads", () => {
  // Checked once with OpenCV's decoder, for every version this covers.
  expect(draw("dqx")).toMatchInlineSnapshot(`
    [
      "#######..#.##.#######",
      "#.....#..###..#.....#",
      "#.###.#.##.##.#.###.#",
      "#.###.#..#.#..#.###.#",
      "#.###.#...#.#.#.###.#",
      "#.....#.....#.#.....#",
      "#######.#.#.#.#######",
      "........##.##........",
      "###.########.##...#..",
      "..###..##.#...#..#..#",
      ".###.###.#..#...#####",
      "#.#..#.#......#....#.",
      "#..#.##.#...#.#.##.##",
      "........#.##.#.#.####",
      "#######.####.###..###",
      "#.....#.#..###.###..#",
      "#.###.#.####.###..#.#",
      "#.###.#...#...#...##.",
      "#.###.#.#.#.#...#...#",
      "#.....#.##....#...##.",
      "#######.#.#.#.#.#.###",
    ]
  `);
});

it("grows with the text and refuses what it cannot hold", () => {
  const width = (n: number) => qr("x".repeat(n))?.length ?? null;
  expect([17, 18, 32, 33, 53, 54, 78, 79, 106, 107].map(width)).toEqual([21, 25, 25, 29, 29, 33, 33, 37, 37, null]);
});
