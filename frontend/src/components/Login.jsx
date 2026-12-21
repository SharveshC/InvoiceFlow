import { useState } from 'react';
import { loginUser } from '../services/api';
import { CopyButton, StatusButton } from './MotionPrimitives';

const DEMO_EMAIL = 'demo@invoiceflow.com';
const EMAIL_FORMAT_REGEX = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const GOOGLE_EMAIL_REGEX =
  /^(?!\.)(?!.*\.\.)[a-z0-9._%+-]+(?<!\.)@(gmail|googlemail)\.com$/;

function Login({ onLoginSuccess, onSwitchToSignup }) {
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (loading) return;
    setError('');

    const normalizedEmail = email.trim().toLowerCase();

    if (!normalizedEmail && !password) {
      setError('Please enter your email and password.');
      return;
    }

    if (!normalizedEmail) {
      setError('Please enter your email address.');
      return;
    }

    if (!EMAIL_FORMAT_REGEX.test(normalizedEmail)) {
      setError('Please enter a valid email address.');
      return;
    }

    if (
      normalizedEmail !== DEMO_EMAIL &&
      !GOOGLE_EMAIL_REGEX.test(normalizedEmail)
    ) {
      setError('Please enter a valid Google (@gmail.com) email address.');
      return;
    }

    if (!password) {
      setError('Please enter your password.');
      return;
    }

    setLoading(true);
    try {
      const data = await loginUser(normalizedEmail, password);
      onLoginSuccess(data);
    } catch (err) {
      setError(err.message || 'Invalid email or password.');
    } finally {
      setLoading(false);
    }
  };

  const handleTryDemo = () => {
    setError('');
    setEmail(DEMO_EMAIL);
    setPassword('demo123');
  };

  return (
    <div className="auth-card">
      {error && (
        <div className="dashboard-alert error" role="alert" aria-live="assertive">
          <span>{error}</span>
        </div>
      )}

      <form onSubmit={handleSubmit} className="auth-form" noValidate>
        <div className="form-group">
          <label htmlFor="login-email">Email Address</label>
          <input
            id="login-email"
            type="email"
            placeholder="name@gmail.com"
            value={email}
            onChange={(e) => {
              setEmail(e.target.value);
              if (error) setError('');
            }}
            disabled={loading}
            autoComplete="email"
            required
          />
        </div>

        <div className="form-group">
          <label htmlFor="login-password">Password</label>
          <div className="password-input-wrap">
            <input
              id="login-password"
              type={showPassword ? 'text' : 'password'}
              placeholder="••••••••"
              value={password}
              onChange={(e) => {
                setPassword(e.target.value);
                if (error) setError('');
              }}
              disabled={loading}
              autoComplete="current-password"
              required
            />
            <button
              type="button"
              className="password-toggle-btn"
              aria-label={showPassword ? 'Hide password' : 'Show password'}
              onClick={() => setShowPassword((prev) => !prev)}
            >
              {showPassword ? (
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94" />
                  <path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19" />
                  <line x1="1" y1="1" x2="23" y2="23" />
                </svg>
              ) : (
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z" />
                  <circle cx="12" cy="12" r="3" />
                </svg>
              )}
            </button>
          </div>
        </div>

        <StatusButton
          type="submit"
          className="btn-primary btn-full"
          disabled={loading}
          status={loading ? 'loading' : error ? 'error' : 'idle'}
          loadingText="Signing in..."
        >
          Sign In
        </StatusButton>
      </form>

      <div className="demo-section">
        <p className="demo-label">Want to try without signing up?</p>
        <button
          type="button"
          className="btn-secondary btn-full"
          onClick={handleTryDemo}
          disabled={loading}
        >
          Try Demo Account
        </button>
        <p className="demo-credentials demo-credentials-row">
          <span>Demo: demo@invoiceflow.com / demo123</span>
          <CopyButton value={DEMO_EMAIL} label="Copy demo email" />
        </p>
      </div>

      <div className="auth-footer">
        <span>Don't have an account? </span>
        <button
          type="button"
          className="link-button"
          onClick={onSwitchToSignup}
        >
          Create an account
        </button>
      </div>
    </div>
  );
}

export default Login;
