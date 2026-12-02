"""Short-lived client/server credentials for a loopback transport test."""
import ssl
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from cryptography.x509.oid import NameOID

from atlas_gate.gate.node_identity import NodeIdentity
from atlas_gate.gate.store import Store
from atlas_gate.node_pki import issue_server


def credentials(root):
    store = Store(":memory:")
    pki = NodeIdentity(store, None, root, "test")
    key = ed25519.Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-gate")])
    csr = x509.CertificateSigningRequestBuilder().subject_name(name).sign(key, None)
    cert_path, key_path = root / "client.pem", root / "client-key.pem"
    try:
        pki.ca()
        cert_path.write_text(pki.issue("test-gate", csr.public_bytes(serialization.Encoding.PEM).decode()))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        server, server_key = issue_server(root, root / "server", ["127.0.0.1"])
    finally:
        store.close()
    ca = str(root / "ca.pem")
    return (dict(ssl_ca_certs=ca, ssl_cert_reqs=ssl.CERT_REQUIRED,
                 ssl_certfile=str(server), ssl_keyfile=str(server_key)),
            dict(ca_file=ca, cert_file=str(cert_path), key_file=str(key_path), direct_lanes=True))
