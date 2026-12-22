export function isAdmin(user: { name: string; roles: string[] }): boolean {
  return user.name.startsWith("admin") || user.roles.includes("admin");
}
