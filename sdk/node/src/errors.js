/** Normalised mvm errors (mirrors sdk/python/src/mvm_client/errors.py). */

export class MvmError extends Error {
  constructor(status, code, message, payload = null, method = null, path = null) {
    super(message);
    this.name = 'MvmError';
    this.status = Number(status);
    this.code = code ?? null;
    this.message = message;
    this.payload = payload;
    this.method = method;
    this.path = path;
  }

  static fromResponse(status, payload, method = null, path = null) {
    let message;
    let code = null;
    let body;
    if (payload && typeof payload === 'object' && !Array.isArray(payload)) {
      message = String(payload.error ?? payload.message ?? JSON.stringify(payload));
      code = payload.code ?? null;
      body = payload;
    } else {
      message = String(payload);
      body = { error: payload };
    }
    return new MvmError(status, code, message, body, method, path);
  }
}

export class MvmTransportError extends MvmError {
  constructor(message, { cause = null, method = null, path = null } = {}) {
    super(0, 'transport', message, null, method, path);
    this.name = 'MvmTransportError';
    this.cause = cause;
  }
}

export class MvmVersionError extends MvmError {
  constructor(message, { required = null, actual = null } = {}) {
    super(0, 'version_mismatch', message);
    this.name = 'MvmVersionError';
    this.required = required;
    this.actual = actual;
  }
}

export class MvmUnsupportedError extends MvmError {
  constructor(message, code = 'unsupported') {
    super(403, code, message);
    this.name = 'MvmUnsupportedError';
  }
}
