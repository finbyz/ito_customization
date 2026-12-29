"""Rapid Router models for the AI scans, kept in this app so that FinByz AI needs no change.

Rapid Router is a gateway that speaks the OpenAI protocol. Its models are named
"rapidrouter/<vendor>/<model>", which LiteLLM does not know: the gateway gets "<vendor>/<model>" through
the OpenAI client. All other models work exactly as FinByz AI made them.
"""

import frappe
from frappe import _
from finbyzai.ai.doctype.llm.llm import LLM, ProviderChatLiteLLM, model_credentials

PREFIX = "rapidrouter/"
# Sent with every call. Thinking makes this model several times dearer and does not read forms better.
MODEL_PARAMS = {"rapidrouter/qwen/qwen4-35b-a3b": {"extra_body": {"reasoning_effort": "none"}}}


class RapidRouterLLM(LLM):
	@property
	def llm(self):
		if not self.name.startswith(PREFIX) or self.supports_image_generation:
			return super().llm
		api_key, api_base = model_credentials(self.name, self.provider)
		if not (api_key and api_base):  # LiteLLM would otherwise look for an OpenAI key on the server
			frappe.throw(_("Set the API Key and the API Base in LLM Provider {0}.").format(self.provider))
		return ProviderChatLiteLLM(
			api_key=api_key,
			api_base=api_base,
			model=self.name.removeprefix(PREFIX),
			custom_llm_provider="openai",
			model_kwargs=dict(MODEL_PARAMS.get(self.name, {})),
		)
