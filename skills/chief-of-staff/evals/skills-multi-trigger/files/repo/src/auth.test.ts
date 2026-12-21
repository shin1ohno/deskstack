import { isAdmin } from "./auth";

test("an admin role is an admin", () => {
  expect(isAdmin({ name: "kim", roles: ["admin"] })).toBe(true);
});
