import { describe, expect, it } from 'vitest';
import { inventoryWithoutSignalWire } from './deploymentInventory';

describe('inventoryWithoutSignalWire', () => {
  it('keeps the URL status from a failed inventory, with nothing listed from SignalWire', () => {
    const body = {
      url: 'https://abc.ngrok-free.app', source: 'env', detected_ngrok_url: 'https://abc.ngrok-free.app',
      error: 'Could not inventory SignalWire resources: 401', code: 'inventory_failed',
    };
    const inv = inventoryWithoutSignalWire(body);
    expect(inv?.url).toBe('https://abc.ngrok-free.app');
    expect(inv?.detected_ngrok_url).toBe('https://abc.ngrok-free.app');
    expect(inv?.managed_numbers).toEqual([]);
    expect(inv?.other_hosts).toEqual([]);
    expect(inv?.prune_candidates).toEqual([]);
  });

  it('has nothing to show when the answer carried no URL status', () => {
    expect(inventoryWithoutSignalWire({ error: 'Admin only' })).toBeNull();
    expect(inventoryWithoutSignalWire(undefined)).toBeNull();
  });
});
