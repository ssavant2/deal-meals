"""
SSL/TLS Configuration Manager.

Handles certificate storage, validation, and uvicorn SSL setup.
Certificates are stored in /certs/ volume (mounted from host).

Usage:
    from ssl_config import ssl_manager

    # Check if SSL is configured and valid
    if ssl_manager.is_ssl_ready():
        ssl_args = ssl_manager.get_uvicorn_ssl_args()
"""

import os
import json
import ssl
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional, Dict, Tuple
from loguru import logger

# Try to import cryptography for cert validation
try:
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.backends import default_backend
    CRYPTO_AVAILABLE = True
except ImportError:
    CRYPTO_AVAILABLE = False
    logger.warning("cryptography not installed - cert validation limited")

# OpenSSL error codes for certificates with outdated, too weak encryption
WEAK_CERT_REASONS = {"EE_KEY_TOO_SMALL", "CA_KEY_TOO_SMALL", "CA_MD_TOO_WEAK"}


class SSLConfigManager:
    """Manages SSL/TLS certificates and configuration."""

    # Default paths
    CERTS_DIR = Path("/certs")
    CERT_FILE = "cert.pem"
    KEY_FILE = "key.pem"
    CONFIG_FILE = "ssl_config.json"

    def __init__(self):
        self.certs_dir = self.CERTS_DIR
        self._ensure_certs_dir()

    def _ensure_certs_dir(self):
        """Create certs directory if it doesn't exist."""
        try:
            self.certs_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            # No permission, or a read-only file system without a /certs mount
            logger.warning(f"Cannot create {self.certs_dir} - running without SSL support")

    @property
    def cert_path(self) -> Path:
        return self.certs_dir / self.CERT_FILE

    @property
    def key_path(self) -> Path:
        return self.certs_dir / self.KEY_FILE

    @property
    def config_path(self) -> Path:
        return self.certs_dir / self.CONFIG_FILE

    def _load_config(self) -> Dict:
        """Load SSL config from JSON file."""
        if self.config_path.exists():
            try:
                with open(self.config_path, 'r') as f:
                    return json.load(f)
            except Exception as e:
                logger.error(f"Failed to load SSL config: {e}")
        return {"enabled": False}

    def _save_config(self, config: Dict):
        """Save SSL config to JSON file."""
        try:
            with open(self.config_path, 'w') as f:
                json.dump(config, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to save SSL config: {e}")
            raise

    def is_ssl_enabled(self) -> bool:
        """Check if SSL is enabled in config."""
        # Check for FORCE_HTTP override first
        if os.environ.get("FORCE_HTTP", "").lower() in ("true", "1", "yes"):
            return False
        return self._load_config().get("enabled", False)

    def has_certificates(self) -> bool:
        """Check if both cert and key files exist."""
        return self.cert_path.exists() and self.key_path.exists()

    def is_ssl_ready(self) -> bool:
        """Check if SSL is enabled AND the web server can use the certificates."""
        return self.is_ssl_enabled() and self.check_saved_certificates()[0]

    def get_uvicorn_ssl_args(self) -> Dict:
        """Get SSL arguments for uvicorn.run() if SSL is ready."""
        if self.is_ssl_ready():
            return {
                "ssl_keyfile": str(self.key_path),
                "ssl_certfile": str(self.cert_path)
            }
        return {}

    def validate_cert_key_pair(self, cert_data: bytes, key_data: bytes) -> Tuple[bool, str]:
        """
        Validate that certificate and private key match.

        Returns:
            (success, message) tuple
        """
        if not CRYPTO_AVAILABLE:
            # Basic check: just verify they look like PEM files
            cert_str = cert_data.decode('utf-8', errors='ignore')
            key_str = key_data.decode('utf-8', errors='ignore')

            if "-----BEGIN CERTIFICATE-----" not in cert_str:
                return False, "ssl.cert_invalid_format"
            if "-----BEGIN" not in key_str or "PRIVATE KEY" not in key_str:
                return False, "ssl.key_invalid_format"
            if "ENCRYPTED" in key_str:
                return False, "ssl.key_password_protected"

            return True, "ssl.cert_key_ok"

        # Parse certificate
        try:
            cert = x509.load_pem_x509_certificate(cert_data, default_backend())
        except Exception as e:
            logger.warning(f"Could not read SSL certificate: {e}")
            return False, "ssl.cert_invalid_format"

        # Parse private key
        try:
            private_key = serialization.load_pem_private_key(
                key_data, password=None, backend=default_backend()
            )
        except TypeError:
            # Raised when the key is encrypted and no password is given
            return False, "ssl.key_password_protected"
        except Exception as e:
            logger.warning(f"Could not read SSL private key: {e}")
            return False, "ssl.key_invalid_format"

        try:
            # Compare the public key in the certificate with the private key's
            cert_pub_bytes = cert.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo
            )
            key_pub_bytes = private_key.public_key().public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo
            )
        except Exception as e:
            logger.warning(f"Could not compare SSL certificate and key: {e}")
            return False, "ssl.cert_unusable"

        if cert_pub_bytes != key_pub_bytes:
            return False, "ssl.cert_key_mismatch"

        return True, "ssl.cert_key_valid"

    def _check_tls_load(self, cert_path: Path, key_path: Path) -> Tuple[bool, str]:
        """
        Load the files the same way as the web server does at startup.

        A certificate can be valid and match its key but still be refused by the
        web server, for example because the key is too short.

        Returns:
            (success, message) tuple
        """
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            # The empty password makes an encrypted key fail directly. Without it,
            # OpenSSL would stop and ask for a password in the terminal.
            context.load_cert_chain(cert_path, key_path, password=lambda: "")
            return True, "ssl.cert_key_valid"
        except ssl.SSLError as e:
            logger.warning(f"The web server cannot use the SSL certificate: {e}")
            if e.reason in WEAK_CERT_REASONS:
                return False, "ssl.cert_too_weak"
            return False, "ssl.cert_unusable"
        except Exception as e:
            logger.warning(f"Could not read the SSL certificate files: {e}")
            return False, "ssl.cert_unreadable"

    def check_saved_certificates(self) -> Tuple[bool, str]:
        """
        Check that the web server can use the saved certificate and key.

        Returns:
            (success, message) tuple
        """
        if not self.has_certificates():
            return False, "ssl.no_cert"

        usable, message = self._check_tls_load(self.cert_path, self.key_path)
        if message == "ssl.cert_unusable":
            # Look for a more specific reason, e.g. a password-protected key
            try:
                valid, reason = self.validate_cert_key_pair(
                    self.cert_path.read_bytes(), self.key_path.read_bytes()
                )
                if not valid:
                    message = reason
            except OSError:
                pass
        return usable, message

    def get_cert_info(self) -> Optional[Dict]:
        """
        Get information about the current certificate.

        Returns:
            Dict with cert info, or None if no cert exists
        """
        if not self.cert_path.exists():
            return None

        try:
            with open(self.cert_path, 'rb') as f:
                cert_data = f.read()

            if not CRYPTO_AVAILABLE:
                return {
                    "exists": True,
                    "details_available": False,
                    "message": "Install cryptography package for certificate details"
                }

            cert = x509.load_pem_x509_certificate(cert_data, default_backend())

            # Extract subject info
            subject_parts = []
            for attr in cert.subject:
                subject_parts.append(f"{attr.oid._name}={attr.value}")

            # Check if expired
            # cryptography >= 42 uses not_valid_after_utc (timezone-aware)
            # older versions use not_valid_after (timezone-naive, assumed UTC)
            try:
                not_valid_after = cert.not_valid_after_utc
                not_valid_before = cert.not_valid_before_utc
            except AttributeError:
                not_valid_after = cert.not_valid_after.replace(tzinfo=timezone.utc)
                not_valid_before = cert.not_valid_before.replace(tzinfo=timezone.utc)

            now = datetime.now(timezone.utc)
            is_expired = not_valid_after < now
            days_until_expiry = (not_valid_after - now).days

            return {
                "exists": True,
                "details_available": True,
                "subject": ", ".join(subject_parts),
                "issuer": ", ".join([f"{attr.oid._name}={attr.value}" for attr in cert.issuer]),
                "not_valid_before": not_valid_before.isoformat(),
                "not_valid_after": not_valid_after.isoformat(),
                "is_expired": is_expired,
                "days_until_expiry": days_until_expiry,
                "serial_number": str(cert.serial_number)
            }

        except Exception as e:
            logger.error(f"Failed to read certificate info: {e}")
            return {
                "exists": True,
                "details_available": False,
                "error": str(e)
            }

    def _write_temp_file(self, data: bytes) -> Path:
        """Write data to a new file in the certs directory, readable only by the app."""
        fd, name = tempfile.mkstemp(prefix=".upload-", suffix=".pem", dir=self.certs_dir)
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        return Path(name)

    def save_certificates(self, cert_data: bytes, key_data: bytes) -> Tuple[bool, str]:
        """
        Save certificate and key after validation.

        The current files are only replaced once the new pair is known to work,
        so a failed upload never breaks a working HTTPS setup.

        Returns:
            (success, message) tuple
        """
        # Validate first
        valid, message = self.validate_cert_key_pair(cert_data, key_data)
        if not valid:
            return False, message

        temp_files = []
        try:
            # Write the new pair next to the current one and test it
            new_cert = self._write_temp_file(cert_data)
            temp_files.append(new_cert)
            new_key = self._write_temp_file(key_data)
            temp_files.append(new_key)

            usable, message = self._check_tls_load(new_cert, new_key)
            if not usable:
                return False, message

            # Keep a copy of the current certificate in case the second step fails
            old_cert = None
            if self.cert_path.exists():
                old_cert = self._write_temp_file(self.cert_path.read_bytes())
                temp_files.append(old_cert)
                os.chmod(old_cert, 0o644)

            # The certificate is public, the key is only readable by the app
            os.chmod(new_cert, 0o644)
            os.chmod(new_key, 0o600)

            os.replace(new_cert, self.cert_path)
            try:
                os.replace(new_key, self.key_path)
            except OSError:
                # Put the old certificate back so it still matches the old key
                if old_cert:
                    os.replace(old_cert, self.cert_path)
                else:
                    self.cert_path.unlink()
                raise

            logger.info("SSL certificates saved successfully")
            return True, "ssl.cert_saved"

        except Exception as e:
            logger.error(f"Failed to save certificates: {e}")
            return False, "ssl.save_failed"

        finally:
            # Files that were moved into place no longer exist under these names
            for path in temp_files:
                try:
                    path.unlink(missing_ok=True)
                except OSError as e:
                    logger.warning(f"Could not remove temporary file {path}: {e}")

    def delete_certificates(self) -> Tuple[bool, str]:
        """
        Delete existing certificates and disable SSL.

        Returns:
            (success, message) tuple
        """
        try:
            if self.cert_path.exists():
                self.cert_path.unlink()
            if self.key_path.exists():
                self.key_path.unlink()

            # Disable SSL in config
            config = self._load_config()
            config["enabled"] = False
            self._save_config(config)

            logger.info("SSL certificates deleted")
            return True, "ssl.cert_deleted"

        except Exception as e:
            logger.error(f"Failed to delete certificates: {e}")
            return False, "ssl.delete_failed"

    def set_ssl_enabled(self, enabled: bool) -> Tuple[bool, str]:
        """
        Enable or disable SSL.

        Returns:
            (success, message) tuple
        """
        if enabled:
            # Refuse a certificate that the web server cannot use after a restart
            usable, message = self.check_saved_certificates()
            if not usable:
                return False, message

        try:
            config = self._load_config()
            config["enabled"] = enabled
            self._save_config(config)

            status = "enabled" if enabled else "disabled"
            logger.info(f"SSL {status}")
            return True, "ssl.enabled" if enabled else "ssl.disabled"

        except Exception as e:
            logger.error(f"Failed to update SSL config: {e}")
            return False, "ssl.save_failed"

    def get_status(self) -> Dict:
        """
        Get complete SSL status for API/GUI.

        Returns:
            Dict with all SSL status information
        """
        config = self._load_config()
        cert_info = self.get_cert_info()
        usable, usable_message = self.check_saved_certificates()
        force_http = os.environ.get("FORCE_HTTP", "").lower() in ("true", "1", "yes")

        return {
            "ssl_enabled": config.get("enabled", False),
            "force_http_override": force_http,
            "effective_ssl": self.is_ssl_ready() and not force_http,
            "has_certificates": self.has_certificates(),
            "certificate_usable": usable,
            "certificate_message_key": None if usable else usable_message,
            "certificate": cert_info,
            "certs_dir": str(self.certs_dir),
            "crypto_available": CRYPTO_AVAILABLE
        }


# Global instance
ssl_manager = SSLConfigManager()
