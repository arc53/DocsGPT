import {
  onAccountDeactivated,
  reportAccountRefusal,
  reportAccountRefusalText,
} from './accountRefusal';

describe('account refusals', () => {
  const handler = vi.fn();
  let off: () => void;
  beforeEach(() => {
    handler.mockReset();
    off = onAccountDeactivated(handler);
  });
  afterEach(() => off());

  it('tells its handlers about a deactivated account only', () => {
    reportAccountRefusal(403, 'workspace_role_required');
    reportAccountRefusal(401, 'account_deactivated');
    expect(handler).not.toHaveBeenCalled();
    reportAccountRefusal(403, 'account_deactivated');
    expect(handler).toHaveBeenCalledTimes(1);
    off();
    reportAccountRefusal(403, 'account_deactivated');
    expect(handler).toHaveBeenCalledTimes(1);
  });

  it("reads an upload's body, JSON or not", () => {
    reportAccountRefusalText(403, '<html>Forbidden</html>');
    reportAccountRefusalText(403, 'null');
    reportAccountRefusalText(500, '{"error":"account_deactivated"}');
    expect(handler).not.toHaveBeenCalled();
    reportAccountRefusalText(403, '{"error":"account_deactivated"}');
    expect(handler).toHaveBeenCalledTimes(1);
  });
});
