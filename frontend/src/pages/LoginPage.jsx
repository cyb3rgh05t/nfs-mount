import { useState } from "react";
import { LogIn, AlertCircle, Eye, EyeOff, User, Lock } from "lucide-react";
import { useAuth } from "../context/AuthContext";

export default function LoginPage() {
  const { login } = useAuth();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPass, setShowPass] = useState(false);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError("");
    setLoading(true);
    try {
      await login(username, password);
    } catch (err) {
      setError(err.message || "Login failed");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="adm-login">
      <div className="adm-login-wrap">
        <div className="adm-login-head">
          <div className="adm-login-logo">
            <img src="/favicon.svg" alt="" />
            <span>NFS Manager</span>
          </div>
          <p className="adm-login-tag">MergerFS &amp; UnionFS</p>
        </div>

        <div className="adm-login-card">
          {error && (
            <div className="adm-login-error">
              <AlertCircle className="w-4 h-4 shrink-0" />
              <span>{error}</span>
            </div>
          )}

          <form onSubmit={handleSubmit}>
            <div className="adm-login-field">
              <label htmlFor="login-user">Username</label>
              <div className="adm-login-input">
                <User className="adm-login-icon" />
                <input
                  id="login-user"
                  type="text"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  placeholder="Enter username"
                  autoComplete="username"
                  autoFocus
                  required
                />
              </div>
            </div>
            <div className="adm-login-field">
              <label htmlFor="login-pass">Password</label>
              <div className="adm-login-input">
                <Lock className="adm-login-icon" />
                <input
                  id="login-pass"
                  type={showPass ? "text" : "password"}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  placeholder="Enter password"
                  autoComplete="current-password"
                  required
                />
                <button
                  type="button"
                  onClick={() => setShowPass(!showPass)}
                  className="adm-login-eye"
                  aria-label={showPass ? "Hide password" : "Show password"}
                >
                  {showPass ? (
                    <EyeOff className="w-4 h-4" />
                  ) : (
                    <Eye className="w-4 h-4" />
                  )}
                </button>
              </div>
            </div>

            <button
              type="submit"
              disabled={loading}
              className="adm-login-submit"
            >
              {loading ? (
                <div className="w-4 h-4 border-2 border-black/30 border-t-black rounded-full animate-spin" />
              ) : (
                <LogIn className="w-4 h-4" />
              )}
              {loading ? "Signing in..." : "Sign In"}
            </button>
          </form>
        </div>

        <p className="adm-login-foot">
          NFS-MergerFS Manager v1.0.0
          <br />
          Developed with <span className="text-red-500">&#9829;</span> by
          cyb3rgh05t
        </p>
      </div>
    </div>
  );
}
