"""Corrections for emoji verification in matrix-nio 0.26.

nio 0.26 moved from libolm to vodozemac and broke verification against every
client except itself:

- the commitment is a hex digest, where the spec wants unpadded base64
  (https://github.com/matrix-nio/matrix-nio/issues/570);
- it names the old MAC method but sends the value of the corrected one.

This follows the open upstream fix, https://github.com/matrix-nio/matrix-nio/pull/573.
The results are what the spec asks for, so it stays harmless once nio has it.
"""
import base64
import copy
import hashlib
import json

MAC_V2 = "hkdf-hmac-sha256.v2"
# The same MAC with libolm's base64 bug. Only for clients that do not offer v2.
MAC_OLD = "hkdf-hmac-sha256"


def sas_commitment(pubkey: str, content: dict) -> str:
    """Unpadded base64 SHA-256 of the SAS public key plus the start content."""
    canonical = json.dumps(content, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(pubkey.encode() + canonical.encode()).digest()
    return base64.b64encode(digest).decode("ascii").rstrip("=")


class _OldMac:
    """An established SAS whose MACs have libolm's base64 bug."""

    def __init__(self, established):
        self._established = established

    def calculate_mac(self, value: str, info: str) -> str:
        return self._established.calculate_mac_invalid_base64(value, info)

    def __getattr__(self, name):
        return getattr(self._established, name)


def fix_nio_sas() -> None:
    """Correct nio's Sas class in place. Safe to call more than once."""
    from nio.crypto import sas as module

    Sas = module.Sas
    # nio 0.25 uses libolm, which gets all of this right.
    if not hasattr(module, "vodozemac") or getattr(Sas, "_mz_fixed", False):
        return

    nio_from_start = Sas.from_key_verification_start.__func__
    nio_accept = Sas.accept_verification
    nio_establish = Sas.establish_sas

    def from_key_verification_start(cls, own_user, own_device, own_fp_key, other_olm_device, event):
        offered = list(event.message_authentication_codes)
        if MAC_V2 in offered and MAC_OLD not in offered:
            # nio turns down a start that does not offer the old name.
            event = copy.copy(event)
            event.message_authentication_codes = offered + [MAC_OLD]
        sas = nio_from_start(cls, own_user, own_device, own_fp_key, other_olm_device, event)
        sas.mac_methods = offered
        sas.commitment = sas_commitment(sas.pubkey, event.source["content"])
        return sas

    def accept_verification(self):
        message = nio_accept(self)
        self.chosen_mac_method = MAC_V2 if MAC_V2 in self.mac_methods else MAC_OLD
        message.content["message_authentication_code"] = self.chosen_mac_method
        message.content["method"] = self._sas_method_v1
        return message

    def check_commitment(self, key):
        return self.commitment == sas_commitment(key, self.start_verification().content)

    def establish_sas(self, their_public_key):
        nio_establish(self, their_public_key)
        # The MAC method is agreed before the keys are exchanged.
        if self.chosen_mac_method == MAC_OLD:
            self.established_sas = _OldMac(self.established_sas)

    Sas._mac_v1 = [MAC_V2, MAC_OLD]
    Sas.from_key_verification_start = classmethod(from_key_verification_start)
    Sas.accept_verification = accept_verification
    Sas._check_commitment = check_commitment
    Sas.establish_sas = establish_sas
    Sas._mz_fixed = True
