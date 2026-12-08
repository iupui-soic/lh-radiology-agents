import { describe, expect, it } from 'vitest';

import { findingName } from '../findingName';

describe('findingName', () => {
  it('is the display name when the producer set one (interpretation 1.2.0)', () => {
    expect(findingName({ toolId: 'effusion-detect', display: 'Pleural effusion',
                         label: 'Pleural effusion; screening signal only, not a read' }))
      .toBe('Pleural effusion');
  });

  it.each([
    ['Pneumothorax (screening p=0.51, raw 0.0298 vs op 0.0098); screening signal only, not a read',
     'Pneumothorax'],
    ['Pleural effusion (screening p=0.77); screening signal only, not a read', 'Pleural effusion'],
    ['Pulmonary edema screening negative (p=0.12 < 0.5, raw 0.004 vs op 0.05); model ran, no finding at threshold -- screening signal only, not a read',
     'Pulmonary edema'],
    ['Pneumothorax; screening signal only, not a read', 'Pneumothorax'],
    ['Consolidation screening negative; model ran, no finding at threshold -- screening signal only, not a read',
     'Consolidation'],
    ['screening model failed: RuntimeError', 'screening model failed: RuntimeError'],
  ])('names a finding without display by the leading words of its label: %s', (label, name) => {
    expect(findingName({ toolId: 'some-detect', label })).toBe(name);
    expect(findingName({ toolId: 'some-detect', label, display: null })).toBe(name);
  });

  it('falls back to the tool id when there is no display and no usable label', () => {
    expect(findingName({ toolId: 'pe-detect', label: '' })).toBe('pe-detect');
    expect(findingName({ toolId: 'pe-detect', label: null })).toBe('pe-detect');
    expect(findingName({ toolId: 'pe-detect', label: '(no name)' })).toBe('(no name)');
  });
});
