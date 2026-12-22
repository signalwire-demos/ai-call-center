import { describe, expect, it } from 'vitest';
import { newUserProblem } from './newUser';

const ok = { email: 'dana@example.com', name: 'Dana', password: 'twelve-chars' };

describe('newUserProblem', () => {
  it('accepts a complete new user', () => {
    expect(newUserProblem(ok)).toBeNull();
  });

  it('says what is missing or wrong, as the server would', () => {
    expect(newUserProblem({ ...ok, email: 'dana' })).toMatch(/email/i);
    expect(newUserProblem({ ...ok, name: '  ' })).toMatch(/name/i);
    expect(newUserProblem({ ...ok, password: 'short' })).toMatch(/12/);
    expect(newUserProblem({ ...ok, password: 'é'.repeat(37) })).toMatch(/72/);   // 74 bytes
  });
});
