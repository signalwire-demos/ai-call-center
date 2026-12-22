/**
 * What's wrong with a new user before it goes to POST /api/admin/users, in
 * the server's own terms (admin.create_user): a valid email, a name, and a
 * password of at least 12 characters (the form requires one, so the person can
 * sign in) and at most 72 bytes (bcrypt's limit). Null when it's fine.
 */
export function newUserProblem(user: { email: string; name: string; password: string }): string | null {
  const email = user.email.trim();
  if (!email || !email.includes('@')) return 'Enter a valid email.';
  if (!user.name.trim()) return 'Enter their name.';
  if (user.password.length < 12) return 'The password must be at least 12 characters.';
  if (new TextEncoder().encode(user.password).length > 72) return 'The password must be at most 72 bytes.';
  return null;
}
