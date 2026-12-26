"""Unit tests for the PayPal PPCP provider (Orders v2 + Vault).

HTTP layer is mocked; the payment object is a stub mirroring the
django-payments BasePayment surface the provider touches, following the
style of the provider tests in django-payments itself.
"""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import MagicMock
from unittest.mock import Mock
from unittest.mock import patch

import pytest
import requests
from django.db import connection
from django.test import RequestFactory
from django.test import TestCase
from django.test import TransactionTestCase
from django.test import override_settings
from testmain.models import Payment

from payments import PaymentError
from payments import PaymentStatus
from payments import RedirectNeeded
from payments.signals import status_changed

from .ppcp import PaypalPPCPProvider
from .ppcp import WalletTokenRevoked

ORDER_ID = "5O190127TN364715T"
CAPTURE_ID = "3C679366HH908993F"
VAULT_ID = "8kk8451t"

OAUTH_RESPONSE = {
    "token_type": "Bearer",
    "access_token": "A21AAFs",
    "expires_in": 32400,
}

CREATE_ORDER_RESPONSE = {
    "id": ORDER_ID,
    "status": "PAYER_ACTION_REQUIRED",
    "links": [
        {
            "href": "https://api-m.sandbox.paypal.com/v2/checkout/orders/" + ORDER_ID,
            "rel": "self",
            "method": "GET",
        },
        {
            "href": "https://www.sandbox.paypal.com/checkoutnow?token=" + ORDER_ID,
            "rel": "payer-action",
            "method": "GET",
        },
    ],
}


def capture_response(status="COMPLETED", vault=None, fee="0.84"):
    response = {
        "id": ORDER_ID,
        "status": status,
        "purchase_units": [
            {
                "payments": {
                    "captures": [
                        {
                            "id": CAPTURE_ID,
                            "status": "COMPLETED",
                            "amount": {"currency_code": "USD", "value": "14.31"},
                            "seller_receivable_breakdown": {
                                "paypal_fee": {
                                    "currency_code": "USD",
                                    "value": fee,
                                },
                            },
                        }
                    ]
                }
            }
        ],
    }
    if vault:
        response["payment_source"] = {
            "paypal": {"attributes": {"vault": {"id": vault, "status": "VAULTED"}}}
        }
    return response


PERSISTED_FIELDS = (
    "status",
    "message",
    "transaction_id",
    "captured_amount",
    "extra_data",
)


class PaymentStub(Payment):
    """testmain's Payment, recording the token hooks the provider calls.

    A real row, so partial saves and the conditional booking UPDATE behave
    as in an application; ``persisted`` holds what reached the database.
    """

    renew_token = None

    class Meta:
        proxy = True
        app_label = "testmain"

    @property
    def renew_token_calls(self):
        return self.__dict__.setdefault("_renew_token_calls", [])

    @property
    def persisted(self):
        rows = type(self).objects.filter(pk=self.pk).values(*PERSISTED_FIELDS)
        return rows.first() or {}

    @property
    def saved(self):
        return type(self).objects.filter(pk=self.pk).exists()

    def get_process_url(self):
        return f"/payments/process/{self.token}/"

    def get_success_url(self):
        return "/payment/success/"

    def get_failure_url(self):
        return "/payment/failure/"

    def get_renew_token(self):
        return self.renew_token

    def set_renew_token(self, token, **kwargs):
        self.renew_token_calls.append((token, kwargs))


def make_payment():
    return PaymentStub.objects.create(
        variant="paypal-ppcp",
        status=PaymentStatus.WAITING,
        currency="USD",
        total=Decimal("14.31"),
        description="Plan purchase",
    )


@override_settings(PAYMENT_HOST="example.com")
class PaypalPPCPProviderTests(TestCase):
    def setUp(self):
        self.provider = PaypalPPCPProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
        )
        self.vault_provider = PaypalPPCPProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
            vault=True,
        )
        self.payment = make_payment()
        self.factory = RequestFactory()

    def _mock_api(self, provider, responses):
        """Patch OAuth + api_post; api_post returns responses in order."""
        provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        mock = MagicMock(side_effect=responses)
        provider.api_post = mock
        return mock

    def test_get_form_creates_order_and_redirects(self):
        api = self._mock_api(self.provider, [CREATE_ORDER_RESPONSE])
        with pytest.raises(RedirectNeeded) as cm:
            self.provider.get_form(self.payment)
        assert (
            str(cm.value)
            == "https://www.sandbox.paypal.com/checkoutnow?token=" + ORDER_ID
        )
        assert self.payment.status == PaymentStatus.WAITING
        assert json.loads(self.payment.extra_data)["ppcp_order"]["id"] == ORDER_ID
        body = api.call_args_list[0].args[1]
        assert body["intent"] == "CAPTURE"
        assert body["purchase_units"][0]["amount"] == {
            "currency_code": "USD",
            "value": "14.31",
        }
        assert "attributes" not in body["payment_source"]["paypal"]

    def test_get_form_vault_variant_requests_vaulting(self):
        api = self._mock_api(self.vault_provider, [CREATE_ORDER_RESPONSE])
        with pytest.raises(RedirectNeeded):
            self.vault_provider.get_form(self.payment)
        body = api.call_args_list[0].args[1]
        assert (
            body["payment_source"]["paypal"]["attributes"]["vault"]["store_in_vault"]
            == "ON_SUCCESS"
        )

    def test_get_form_reuses_existing_order(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        api = self._mock_api(self.provider, [])
        with pytest.raises(RedirectNeeded):
            self.provider.get_form(self.payment)
        api.assert_not_called()

    def test_process_data_captures_and_confirms(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.provider, [capture_response()])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        response = self.provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert response.url == self.payment.get_success_url()
        # Assert on PERSISTED state: change_status saves only status+message,
        # so the provider must have explicitly saved the capture bookkeeping.
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID
        assert self.payment.persisted["captured_amount"] == self.payment.total
        assert "ppcp_capture" in json.loads(self.payment.persisted["extra_data"])

    def test_process_data_stores_vault_token(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.vault_provider, [capture_response(vault=VAULT_ID)])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        self.vault_provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.CONFIRMED
        token, kwargs = self.payment.renew_token_calls[0]
        assert token == VAULT_ID
        assert kwargs == {}

    def test_process_data_without_approval_rejects(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        api = self._mock_api(self.provider, [])
        request = self.factory.get(self.payment.get_process_url(), {"token": ORDER_ID})
        response = self.provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.REJECTED
        assert response.url == self.payment.get_failure_url()
        api.assert_not_called()

    def test_process_data_order_mismatch_fails(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.provider, [])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": "OTHER-ORDER", "PayerID": "PAYER123"},
        )
        with pytest.raises(PaymentError):
            self.provider.process_data(self.payment, request)

    def test_process_data_already_confirmed_is_idempotent(self):
        self.payment.status = PaymentStatus.CONFIRMED
        api = self._mock_api(self.provider, [])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        response = self.provider.process_data(self.payment, request)
        assert response.url == self.payment.get_success_url()
        api.assert_not_called()

    def test_autocomplete_with_wallet_charges_vault_token(self):
        self.payment.renew_token = VAULT_ID
        api = self._mock_api(self.vault_provider, [capture_response()])
        self.vault_provider.autocomplete_with_wallet(self.payment)
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID
        assert "ppcp_capture" in json.loads(self.payment.persisted["extra_data"])
        body = api.call_args_list[0].args[1]
        assert body["payment_source"]["token"] == {
            "id": VAULT_ID,
            "type": "PAYMENT_METHOD_TOKEN",
        }

    def test_autocomplete_with_wallet_uses_overridden_payment_source(self):
        class CardVaultProvider(PaypalPPCPProvider):
            def get_renewal_payment_source(self, payment, renew_token):
                return {"card": {"vault_id": renew_token}}

        provider = CardVaultProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
            vault=True,
        )
        self.payment.renew_token = VAULT_ID
        api = self._mock_api(provider, [capture_response()])
        provider.autocomplete_with_wallet(self.payment)
        assert self.payment.status == PaymentStatus.CONFIRMED
        body = api.call_args_list[0].args[1]
        assert body["payment_source"] == {"card": {"vault_id": VAULT_ID}}

    def test_autocomplete_with_wallet_captures_created_order(self):
        self.payment.renew_token = VAULT_ID
        created = {"id": ORDER_ID, "status": "CREATED"}
        self._mock_api(self.vault_provider, [created, capture_response()])
        self.vault_provider.autocomplete_with_wallet(self.payment)
        assert self.payment.status == PaymentStatus.CONFIRMED

    def test_autocomplete_with_wallet_without_token_fails(self):
        with pytest.raises(PaymentError):
            self.provider.autocomplete_with_wallet(self.payment)

    def test_refund(self):
        self.payment.transaction_id = CAPTURE_ID
        self.payment.captured_amount = self.payment.total
        api = self._mock_api(self.provider, [{"status": "COMPLETED"}])
        refunded = self.provider.refund(self.payment, Decimal("5.00"))
        assert refunded == Decimal("5.00")
        url = api.call_args_list[0].args[0]
        assert CAPTURE_ID in url

    def test_refund_without_capture_fails(self):
        with pytest.raises(PaymentError):
            self.provider.refund(self.payment)

    def test_get_access_token_caches(self):
        with patch("payments.paypal.ppcp.requests.post") as mock_post:
            mock_post.return_value.ok = True
            mock_post.return_value.json.return_value = OAUTH_RESPONSE
            token1 = self.provider.get_access_token()
            token2 = self.provider.get_access_token()
        assert token1 == "Bearer A21AAFs"
        assert token1 == token2
        assert mock_post.call_count == 1

    def test_init_rejects_unknown_kwargs(self):
        with pytest.raises(TypeError):
            PaypalPPCPProvider(
                client_id="client-id",
                secret="secret",
                unexpected_option=True,
            )

    def test_init_rejects_preauthorization(self):
        """capture=False (pre-authorization) is not implemented yet.

        The legacy PaypalProvider authorizes in this mode; failing at
        configuration time prevents a migrating integrator from silently
        capturing payments they meant to only authorize.
        """
        with pytest.raises(NotImplementedError):
            PaypalPPCPProvider(
                client_id="client-id",
                secret="secret",
                capture=False,
            )

    def test_api_post_sends_idempotency_header(self):
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        with patch("payments.paypal.ppcp.requests.post") as mock_post:
            mock_post.return_value.ok = True
            mock_post.return_value.json.return_value = {"id": ORDER_ID}
            result = self.provider.api_post(
                self.provider.orders_url, {"intent": "CAPTURE"}, request_id="create-x"
            )
        assert result == {"id": ORDER_ID}
        headers = mock_post.call_args.kwargs["headers"]
        assert headers["PayPal-Request-Id"] == "create-x"
        assert headers["Authorization"] == "Bearer A21AAFs"

    def test_api_post_logs_and_raises_on_error(self):
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        with patch("payments.paypal.ppcp.requests.post") as mock_post:
            mock_post.return_value.ok = False
            mock_post.return_value.status_code = 422
            mock_post.return_value.text = '{"name": "UNPROCESSABLE_ENTITY"}'
            mock_post.return_value.raise_for_status.side_effect = requests.HTTPError(
                "422"
            )
            with (
                self.assertLogs("payments.paypal.ppcp", level="WARNING"),
                pytest.raises(requests.HTTPError),
            ):
                self.provider.api_post(self.provider.orders_url)

    def test_get_form_saves_unsaved_payment(self):
        self.payment.id = None
        self._mock_api(self.provider, [CREATE_ORDER_RESPONSE])
        with pytest.raises(RedirectNeeded):
            self.provider.get_form(self.payment)
        assert self.payment.saved

    def test_get_form_without_approval_link_fails(self):
        no_link_order = {"id": ORDER_ID, "status": "CREATED", "links": []}
        self._mock_api(self.provider, [no_link_order])
        with pytest.raises(PaymentError):
            self.provider.get_form(self.payment)

    def test_process_data_incomplete_capture_rejects(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.provider, [{"id": ORDER_ID, "status": "PENDING"}])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        response = self.provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.REJECTED
        assert response.url == self.payment.get_failure_url()

    def test_process_data_capture_without_capture_object_fails(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(
            self.provider,
            [{"id": ORDER_ID, "status": "COMPLETED", "purchase_units": []}],
        )
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        with pytest.raises(PaymentError):
            self.provider.process_data(self.payment, request)

    def test_extract_capture_empty_captures_list_fails(self):
        with pytest.raises(PaymentError):
            PaypalPPCPProvider._extract_capture(
                {"id": ORDER_ID, "purchase_units": [{"payments": {"captures": []}}]}
            )

    def _pending_capture_response(self):
        """Order COMPLETED but the capture itself not settled (eCheck)."""
        response = capture_response()
        capture = response["purchase_units"][0]["payments"]["captures"][0]
        capture["status"] = "PENDING"
        capture["status_details"] = {"reason": "ECHECK"}
        del capture["seller_receivable_breakdown"]
        return response

    def test_process_data_pending_capture_stays_waiting(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.provider, [self._pending_capture_response()])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        response = self.provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.WAITING
        assert "ECHECK" in self.payment.message
        assert response.url == self.payment.get_success_url()
        # Nothing settled: no captured amount is booked, but the capture id
        # is persisted so the payment can be reconciled after settlement.
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID
        assert self.payment.persisted["captured_amount"] == Decimal("0")

    def test_process_data_capture_of_another_amount_is_not_booked(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        response = capture_response(vault=VAULT_ID)
        capture = response["purchase_units"][0]["payments"]["captures"][0]
        capture["amount"]["value"] = "0.01"
        self._mock_api(self.vault_provider, [response])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        self.vault_provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.WAITING
        assert self.payment.persisted["captured_amount"] == Decimal(0)
        assert self.payment.renew_token_calls == []

    def test_process_data_pending_capture_does_not_arm_vault(self):
        response = self._pending_capture_response()
        response["payment_source"] = {
            "paypal": {"attributes": {"vault": {"id": VAULT_ID, "status": "VAULTED"}}}
        }
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.vault_provider, [response])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        self.vault_provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.WAITING
        assert self.payment.renew_token_calls == []

    def test_autocomplete_with_wallet_pending_capture_stays_waiting(self):
        self.payment.renew_token = VAULT_ID
        self._mock_api(self.vault_provider, [self._pending_capture_response()])
        self.vault_provider.autocomplete_with_wallet(self.payment)
        assert self.payment.status == PaymentStatus.WAITING
        assert "ECHECK" in self.payment.message
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID
        assert self.payment.persisted["captured_amount"] == Decimal("0")

    def test_book_capture_is_a_subclass_hook(self):
        """Integrations store extra bookkeeping (e.g. the PayPal fee) here."""
        booked = {}

        class FeeBookingProvider(PaypalPPCPProvider):
            def _book_capture(self, payment, capture):
                super()._book_capture(payment, capture)
                fee = capture["seller_receivable_breakdown"]["paypal_fee"]
                booked["fee"] = fee["value"]

        provider = FeeBookingProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
        )
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(provider, [capture_response(fee="0.84")])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert booked["fee"] == "0.84"

    def test_process_data_capture_without_fee_breakdown_confirms(self):
        response_without_fee = capture_response()
        del response_without_fee["purchase_units"][0]["payments"]["captures"][0][
            "seller_receivable_breakdown"
        ]
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.provider, [response_without_fee])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        self.provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.CONFIRMED

    def test_autocomplete_with_wallet_api_error_sets_error_status(self):
        self.payment.renew_token = VAULT_ID
        self._mock_api(self.vault_provider, requests.HTTPError("boom"))
        self.vault_provider.autocomplete_with_wallet(self.payment)
        assert self.payment.status == PaymentStatus.ERROR

    def test_autocomplete_with_wallet_incomplete_capture_rejects(self):
        self.payment.renew_token = VAULT_ID
        created = {"id": ORDER_ID, "status": "CREATED"}
        still_pending = {"id": ORDER_ID, "status": "PENDING"}
        self._mock_api(self.vault_provider, [created, still_pending])
        self.vault_provider.autocomplete_with_wallet(self.payment)
        assert self.payment.status == PaymentStatus.REJECTED

    def test_autocomplete_with_wallet_without_fee_breakdown_confirms(self):
        response_without_fee = capture_response()
        del response_without_fee["purchase_units"][0]["payments"]["captures"][0][
            "seller_receivable_breakdown"
        ]
        self.payment.renew_token = VAULT_ID
        self._mock_api(self.vault_provider, [response_without_fee])
        self.vault_provider.autocomplete_with_wallet(self.payment)
        assert self.payment.status == PaymentStatus.CONFIRMED

    def test_refund_full_amount_without_argument(self):
        self.payment.transaction_id = CAPTURE_ID
        self.payment.captured_amount = self.payment.total
        api = self._mock_api(self.provider, [{"status": "COMPLETED"}])
        refunded = self.provider.refund(self.payment)
        assert refunded == self.payment.total
        body = api.call_args_list[0].args[1]
        assert body == {}

    def test_refund_failed_status_raises(self):
        self.payment.transaction_id = CAPTURE_ID
        self._mock_api(self.provider, [{"status": "FAILED"}])
        with pytest.raises(PaymentError):
            self.provider.refund(self.payment, Decimal("5.00"))

    def _mock_delete(self, status_code):
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        patcher = patch("payments.paypal.ppcp.requests.delete")
        mock_delete = patcher.start()
        self.addCleanup(patcher.stop)
        mock_delete.return_value.status_code = status_code
        mock_delete.return_value.ok = status_code < 400
        if status_code >= 400:
            mock_delete.return_value.raise_for_status.side_effect = requests.HTTPError(
                str(status_code)
            )
        return mock_delete

    def test_erase_wallet(self):
        mock_delete = self._mock_delete(204)
        self.provider.erase_wallet(VAULT_ID)
        url = mock_delete.call_args.args[0]
        assert (
            url
            == "https://api-m.sandbox.paypal.com/v3/vault/payment-tokens/" + VAULT_ID
        )

    def test_erase_wallet_already_gone_is_ok(self):
        self._mock_delete(404)
        self.provider.erase_wallet(VAULT_ID)

    def test_erase_wallet_error_raises(self):
        self._mock_delete(500)
        with pytest.raises(requests.HTTPError):
            self.provider.erase_wallet(VAULT_ID)


def http_error(status_code, details=None):
    """A requests.HTTPError carrying a PayPal-shaped error body."""
    response = Mock()
    response.status_code = status_code
    response.json.return_value = {"details": details or []}
    return requests.HTTPError("boom", response=response)


class RenewalResilienceTests(PaypalPPCPProviderTests):
    """Merchant-initiated renewals must not explode, retry forever or lie."""

    def test_capture_step_failure_does_not_escape(self):
        """An error escaping here lands in whatever schedules the renewals
        and can abort a whole batch of unrelated accounts."""
        self.payment.renew_token = VAULT_ID
        created = {"id": ORDER_ID, "status": "CREATED"}
        self._mock_api(self.vault_provider, [created, http_error(500)])

        self.vault_provider.autocomplete_with_wallet(self.payment)

        assert self.payment.status == PaymentStatus.ERROR
        assert "capture failed" in self.payment.message
        # The order response is persisted before the capture is attempted.
        assert "ppcp_order" in json.loads(self.payment.persisted["extra_data"])

    def test_revoked_token_raises_so_billing_can_be_disarmed(self):
        """A 404 on the token means it is gone for good; without a distinct
        signal the caller retries a dead token on every schedule slot."""
        self.payment.renew_token = VAULT_ID
        self._mock_api(self.vault_provider, http_error(404))

        with pytest.raises(WalletTokenRevoked):
            self.vault_provider.autocomplete_with_wallet(self.payment)

        assert self.payment.status == PaymentStatus.ERROR

    def test_revoked_token_is_invalidated_on_models_that_support_it(self):
        """Same contract as the PayU provider: a model that can drop its dead
        token gets told to, so renewal tasks stop selecting the account even
        when the caller does not handle WalletTokenRevoked itself."""
        invalidated = []
        self.payment.invalidate_renew_token = lambda: invalidated.append(True)
        self.payment.renew_token = VAULT_ID
        self._mock_api(self.vault_provider, http_error(404))

        with pytest.raises(WalletTokenRevoked):
            self.vault_provider.autocomplete_with_wallet(self.payment)

        assert invalidated == [True]

    def test_transient_failure_keeps_the_token(self):
        """A decline or outage must never drop a paying customer's token."""
        invalidated = []
        self.payment.invalidate_renew_token = lambda: invalidated.append(True)
        self.payment.renew_token = VAULT_ID
        self._mock_api(
            self.vault_provider, http_error(500, [{"issue": "INTERNAL_SERVER_ERROR"}])
        )

        self.vault_provider.autocomplete_with_wallet(self.payment)

        assert invalidated == []

    def test_transient_failure_is_not_treated_as_revoked(self):
        """A false positive would disarm a paying customer's billing."""
        self.payment.renew_token = VAULT_ID
        self._mock_api(
            self.vault_provider, http_error(500, [{"issue": "INTERNAL_SERVER_ERROR"}])
        )

        self.vault_provider.autocomplete_with_wallet(self.payment)

        assert self.payment.status == PaymentStatus.ERROR

    def test_renewal_request_id_is_an_override_point(self):
        """Integrations whose retries create a new payment row per attempt
        scope the idempotency key to what is being paid instead."""
        calls = []

        class ScopedProvider(PaypalPPCPProvider):
            @staticmethod
            def _renewal_request_id(payment, step):
                calls.append(step)
                return f"renew-{step}-scoped"

        provider = ScopedProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
            vault=True,
        )
        self.payment.renew_token = VAULT_ID
        api = self._mock_api(provider, [capture_response()])
        provider.autocomplete_with_wallet(self.payment)

        assert api.call_args_list[0].kwargs["request_id"] == "renew-order-scoped"
        assert calls == ["order"]


class CaptureWebhookTests(PaypalPPCPProviderTests):
    """apply_capture_webhook / apply_refund_webhook state transitions."""

    def _capture(self, status="COMPLETED", **extra):
        capture = {
            "id": CAPTURE_ID,
            "status": status,
            "amount": {"currency_code": "USD", "value": "14.31"},
        }
        capture.update(extra)
        return capture

    def test_completed_capture_confirms_and_books(self):
        new_status = self.provider.apply_capture_webhook(self.payment, self._capture())

        assert new_status == PaymentStatus.CONFIRMED
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID
        assert self.payment.persisted["captured_amount"] == self.payment.total

    def test_capture_of_another_amount_is_not_booked(self):
        capture = self._capture(amount={"currency_code": "USD", "value": "0.01"})

        new_status = self.provider.apply_capture_webhook(self.payment, capture)

        assert new_status == PaymentStatus.WAITING
        assert self.payment.status == PaymentStatus.WAITING
        assert self.payment.persisted["captured_amount"] == Decimal(0)
        assert "0.01 USD" in self.payment.message

    def test_capture_in_another_currency_is_not_booked(self):
        capture = self._capture(amount={"currency_code": "EUR", "value": "14.31"})

        new_status = self.provider.apply_capture_webhook(self.payment, capture)

        assert new_status == PaymentStatus.WAITING
        assert self.payment.persisted["captured_amount"] == Decimal(0)

    def test_completed_capture_is_idempotent(self):
        self.provider.apply_capture_webhook(self.payment, self._capture())

        new_status = self.provider.apply_capture_webhook(self.payment, self._capture())

        assert new_status is None
        assert self.payment.status == PaymentStatus.CONFIRMED

    def test_denied_capture_rejects(self):
        new_status = self.provider.apply_capture_webhook(
            self.payment, self._capture(status="DENIED")
        )

        assert new_status == PaymentStatus.REJECTED
        assert self.payment.status == PaymentStatus.REJECTED

    def test_denial_never_demotes_a_confirmed_payment(self):
        """PayPal can deliver events out of order."""
        self.payment.change_status(PaymentStatus.CONFIRMED)

        new_status = self.provider.apply_capture_webhook(
            self.payment, self._capture(status="DENIED")
        )

        assert new_status is None
        assert self.payment.status == PaymentStatus.CONFIRMED

    def test_completed_webhook_never_confirms_a_refunded_payment(self):
        """PayPal redelivers an event until it is answered, even after a refund."""
        self.payment.change_status(PaymentStatus.REFUNDED)

        new_status = self.provider.apply_capture_webhook(self.payment, self._capture())

        assert new_status is None
        assert self.payment.persisted["status"] == PaymentStatus.REFUNDED

    def test_pending_webhook_never_demotes_a_confirmed_payment(self):
        """The PENDING event of an eCheck can arrive after its COMPLETED one."""
        self.payment.change_status(PaymentStatus.CONFIRMED)

        new_status = self.provider.apply_capture_webhook(
            self.payment, self._capture(status="PENDING")
        )

        assert new_status is None
        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED

    def test_denial_never_demotes_a_refunded_payment(self):
        self.payment.change_status(PaymentStatus.REFUNDED)

        new_status = self.provider.apply_capture_webhook(
            self.payment, self._capture(status="DENIED")
        )

        assert new_status is None
        assert self.payment.persisted["status"] == PaymentStatus.REFUNDED

    def test_pending_capture_stays_waiting(self):
        new_status = self.provider.apply_capture_webhook(
            self.payment,
            self._capture(status="PENDING", status_details={"reason": "ECHECK"}),
        )

        assert new_status == PaymentStatus.WAITING
        assert "ECHECK" in self.payment.message

    def test_full_refund_marks_refunded(self):
        self.payment.captured_amount = self.payment.total
        refund = {
            "id": "REFUND-1",
            "amount": {"currency_code": "USD", "value": str(self.payment.total)},
        }

        new_status = self.provider.apply_refund_webhook(self.payment, refund)

        assert new_status == PaymentStatus.REFUNDED
        assert self.payment.status == PaymentStatus.REFUNDED

    def test_partial_refund_only_records(self):
        self.payment.status = PaymentStatus.CONFIRMED
        self.payment.captured_amount = self.payment.total
        refund = {"id": "REFUND-2", "amount": {"currency_code": "USD", "value": "1.00"}}

        new_status = self.provider.apply_refund_webhook(self.payment, refund)

        assert new_status is None
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert "ppcp_refund_webhook" in json.loads(self.payment.extra_data)


EARLIER_CAPTURE_ID = "1AB23456CD789012E"


@override_settings(PAYMENT_HOST="example.com")
class ConcurrentCaptureTests(TestCase):
    """Two callbacks racing for one payment row.

    The buyer's return (or a renewal) books the capture while PayPal's
    webhook for it is already on its way and has read the row as it was
    before. The webhook landing second must neither confirm the payment
    again nor overwrite what the first booking saved.
    """

    def setUp(self):
        self.provider = PaypalPPCPProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
            vault=True,
        )
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        self.payment = make_payment()
        self.read_by_webhook = PaymentStub.objects.get(pk=self.payment.pk)
        self.confirmations = []
        status_changed.connect(self._count_confirmation)
        self.addCleanup(status_changed.disconnect, self._count_confirmation)

    def _count_confirmation(self, sender, instance, **kwargs):
        if instance.status == PaymentStatus.CONFIRMED:
            self.confirmations.append(instance.pk)

    def _capture(self, status="COMPLETED", capture_id=CAPTURE_ID):
        return {
            "id": capture_id,
            "status": status,
            "amount": {"currency_code": "USD", "value": "14.31"},
        }

    def _book_by_return(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self.provider.api_post = MagicMock(
            return_value=capture_response(vault=VAULT_ID)
        )
        request = RequestFactory().get(
            "/payments/process/", {"token": ORDER_ID, "PayerID": "PAYER123"}
        )
        self.provider.process_data(self.payment, request)

    def test_webhook_read_before_the_return_booked_confirms_only_once(self):
        self._book_by_return()

        new_status = self.provider.apply_capture_webhook(
            self.read_by_webhook, self._capture()
        )

        assert new_status is None
        assert self.confirmations == [self.payment.pk]
        persisted = self.payment.persisted
        assert persisted["status"] == PaymentStatus.CONFIRMED
        assert "ppcp_capture" in json.loads(persisted["extra_data"])

    def test_pending_webhook_read_before_the_return_booked_never_demotes(self):
        self._book_by_return()

        new_status = self.provider.apply_capture_webhook(
            self.read_by_webhook, self._capture(status="PENDING")
        )

        assert new_status is None
        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED

    def test_capture_held_pending_still_settles_by_webhook(self):
        PaymentStub.objects.filter(pk=self.payment.pk).update(transaction_id=CAPTURE_ID)

        new_status = self.provider.apply_capture_webhook(
            self.read_by_webhook, self._capture()
        )

        assert new_status == PaymentStatus.CONFIRMED
        assert self.payment.persisted["captured_amount"] == self.payment.total

    def test_webhook_of_another_capture_never_rebinds_a_booked_payment(self):
        self._book_by_return()

        with self.assertLogs("payments.paypal.ppcp", level="ERROR") as logs:
            new_status = self.provider.apply_capture_webhook(
                self.read_by_webhook, self._capture(capture_id=EARLIER_CAPTURE_ID)
            )

        assert new_status is None
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID
        assert EARLIER_CAPTURE_ID in logs.output[-1]

    def test_return_after_the_webhook_booked_keeps_its_capture_response(self):
        self.provider.apply_capture_webhook(self.read_by_webhook, self._capture())

        self._book_by_return()

        assert self.confirmations == [self.payment.pk]
        persisted = self.payment.persisted
        assert persisted["status"] == PaymentStatus.CONFIRMED
        assert "ppcp_capture" in json.loads(persisted["extra_data"])

    def test_return_after_the_webhook_booked_still_vaults_the_wallet(self):
        self.provider.apply_capture_webhook(self.read_by_webhook, self._capture())

        self._book_by_return()

        assert self.payment.renew_token_calls == [(VAULT_ID, {})]

    def test_webhook_losing_to_the_return_still_records_its_event(self):
        self._book_by_return()

        self.provider.apply_capture_webhook(self.read_by_webhook, self._capture())

        extra_data = json.loads(self.payment.persisted["extra_data"])
        assert extra_data["ppcp_capture_webhook"]["id"] == CAPTURE_ID
        assert "ppcp_capture" in extra_data

    def test_renewal_losing_to_the_webhook_keeps_its_capture_response(self):
        def api_post(*args, **kwargs):
            self.provider.apply_capture_webhook(self.read_by_webhook, self._capture())
            return capture_response()

        self.payment.renew_token = VAULT_ID
        self.provider.api_post = MagicMock(side_effect=api_post)

        self.provider.autocomplete_with_wallet(self.payment)

        assert self.confirmations == [self.payment.pk]
        extra_data = json.loads(self.payment.persisted["extra_data"])
        assert extra_data["ppcp_capture"]["id"] == ORDER_ID

    def test_ignored_webhook_never_restores_a_refund_committed_meanwhile(self):
        """The webhook read the payment confirmed, then an admin refund committed."""
        self.payment.change_status(PaymentStatus.CONFIRMED)
        read_confirmed = PaymentStub.objects.get(pk=self.payment.pk)
        PaymentStub.objects.filter(pk=self.payment.pk).update(
            status=PaymentStatus.REFUNDED, captured_amount=0
        )

        self.provider.apply_capture_webhook(
            read_confirmed, self._capture(status="PENDING")
        )

        persisted = self.payment.persisted
        assert persisted["status"] == PaymentStatus.REFUNDED
        assert persisted["captured_amount"] == 0
        assert "ppcp_capture_webhook" in json.loads(persisted["extra_data"])

    def test_losing_webhook_sees_the_booked_payment(self):
        """Saves after a lost claim must not snapshot stale amounts (history)."""
        self._book_by_return()

        self.provider.apply_capture_webhook(self.read_by_webhook, self._capture())

        assert self.read_by_webhook.status == PaymentStatus.CONFIRMED
        assert self.read_by_webhook.captured_amount == self.payment.total

    def test_renewal_never_books_over_a_capture_booked_while_in_flight(self):
        def api_post(*args, **kwargs):
            PaymentStub.objects.filter(pk=self.payment.pk).update(
                transaction_id=EARLIER_CAPTURE_ID,
                captured_amount=self.payment.total,
                status=PaymentStatus.CONFIRMED,
            )
            return capture_response()

        self.payment.renew_token = VAULT_ID
        self.provider.api_post = MagicMock(side_effect=api_post)

        with self.assertLogs("payments.paypal.ppcp", level="ERROR"):
            self.provider.autocomplete_with_wallet(self.payment)

        assert self.confirmations == []
        assert self.payment.persisted["transaction_id"] == EARLIER_CAPTURE_ID


@override_settings(PAYMENT_HOST="example.com")
class CaptureBookingTransactionTests(TransactionTestCase):
    """Claim and booking share one transaction outside a request transaction.

    The webhook view and renewal tasks run in autocommit. Were the claim its
    own statement, its row lock would end before the booking, and a second
    webhook for the same waiting capture could claim and confirm it again.
    """

    def setUp(self):
        self.provider = PaypalPPCPProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
        )
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        self.payment = make_payment()
        self.booked_in_transaction = []
        book_capture = self.provider._book_capture

        def recording_book_capture(payment, capture):
            self.booked_in_transaction.append(connection.in_atomic_block)
            book_capture(payment, capture)

        self.provider._book_capture = recording_book_capture

    def test_webhook_books_in_the_claims_transaction(self):
        self.provider.apply_capture_webhook(
            self.payment,
            {
                "id": CAPTURE_ID,
                "status": "COMPLETED",
                "amount": {"currency_code": "USD", "value": "14.31"},
            },
        )

        assert self.booked_in_transaction == [True]

    def test_renewal_books_in_the_claims_transaction(self):
        self.payment.renew_token = VAULT_ID
        self.provider.api_post = MagicMock(return_value=capture_response())

        self.provider.autocomplete_with_wallet(self.payment)

        assert self.booked_in_transaction == [True]


def paypal_response(status_code, body):
    """A real requests.Response, so api_post's raise_for_status() runs for real."""
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(body).encode()
    response.url = (
        f"https://api-m.sandbox.paypal.com/v2/checkout/orders/{ORDER_ID}/capture"
    )
    return response


def unprocessable_body(issue, redirect=True):
    """PayPal's 422 capture body, as production logged it on 2026-12-01."""
    links = [
        {
            "href": "https://developer.paypal.com/api/rest/reference/orders/v2/"
            f"errors/#{issue}",
            "rel": "information_link",
            "method": "GET",
        }
    ]
    if redirect:
        links.append(
            {
                "href": "https://www.paypal.com/checkoutnow?token=" + ORDER_ID,
                "rel": "redirect",
                "method": "GET",
            }
        )
    return {
        "name": "UNPROCESSABLE_ENTITY",
        "details": [
            {
                "issue": issue,
                "description": "The instrument presented  was either declined by "
                "the processor or bank, or it can't be used for this payment.",
            }
        ],
        "message": "The requested action could not be performed, semantically "
        "incorrect, or failed business validation.",
        "debug_id": "e56a1231ae9c1",
        "links": links,
    }


class CaptureDeclineTests(TestCase):
    """The buyer's return must never 500 when PayPal refuses the capture."""

    def setUp(self):
        self.provider = PaypalPPCPProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
        )
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        self.payment = make_payment()
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self.request = RequestFactory().get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )

    def _capture(self, *responses):
        with patch("payments.paypal.ppcp.requests.post", side_effect=responses) as post:
            result = self.provider.process_data(self.payment, self.request)
        return result, post

    def test_instrument_declined_sends_buyer_back_to_paypal(self):
        response, _ = self._capture(
            paypal_response(422, unprocessable_body("INSTRUMENT_DECLINED"))
        )
        assert response.url == "https://www.paypal.com/checkoutnow?token=" + ORDER_ID
        assert self.payment.persisted["status"] == PaymentStatus.WAITING
        assert "INSTRUMENT_DECLINED" in self.payment.persisted["message"]

    def test_instrument_declined_without_redirect_link_uses_approve_link(self):
        response, _ = self._capture(
            paypal_response(
                422, unprocessable_body("INSTRUMENT_DECLINED", redirect=False)
            )
        )
        assert (
            response.url
            == "https://www.sandbox.paypal.com/checkoutnow?token=" + ORDER_ID
        )

    def test_unapproved_order_sends_buyer_back_to_approve_it(self):
        """A stale return URL reopened after a decline: PayPal answers
        ORDER_NOT_APPROVED and asks to redirect the payer to the approve link."""
        response, _ = self._capture(
            paypal_response(
                422, unprocessable_body("ORDER_NOT_APPROVED", redirect=False)
            )
        )
        assert (
            response.url
            == "https://www.sandbox.paypal.com/checkoutnow?token=" + ORDER_ID
        )
        assert self.payment.persisted["status"] == PaymentStatus.WAITING
        assert "ORDER_NOT_APPROVED" in self.payment.persisted["message"]

    def test_capture_after_decline_uses_a_fresh_idempotency_key(self):
        """Re-sending the declined attempt's PayPal-Request-Id could replay
        the decline instead of charging the newly chosen funding source."""
        _, first = self._capture(
            paypal_response(422, unprocessable_body("INSTRUMENT_DECLINED"))
        )
        response, second = self._capture(paypal_response(201, capture_response()))

        first_key = first.call_args.kwargs["headers"]["PayPal-Request-Id"]
        second_key = second.call_args.kwargs["headers"]["PayPal-Request-Id"]
        assert first_key == f"capture-{self.payment.token}"
        assert second_key != first_key
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert response.url == self.payment.get_success_url()

    def test_unpayable_order_is_rejected_cleanly(self):
        response, _ = self._capture(
            paypal_response(422, unprocessable_body("PAYER_CANNOT_PAY"))
        )
        assert response.url == self.payment.get_failure_url()
        assert self.payment.persisted["status"] == PaymentStatus.REJECTED
        assert "PAYER_CANNOT_PAY" in self.payment.persisted["message"]

    def test_unknown_422_issue_still_raises(self):
        """An issue we have not classified (ORDER_ALREADY_CAPTURED means the
        money moved) must reach Sentry, not be written off as a decline."""
        with pytest.raises(requests.HTTPError):
            self._capture(
                paypal_response(422, unprocessable_body("ORDER_ALREADY_CAPTURED"))
            )
        assert self.payment.status == PaymentStatus.WAITING

    def test_server_error_still_raises(self):
        with pytest.raises(requests.HTTPError):
            self._capture(paypal_response(500, {"name": "INTERNAL_SERVER_ERROR"}))
