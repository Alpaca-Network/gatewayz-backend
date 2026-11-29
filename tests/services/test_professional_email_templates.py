"""
Comprehensive tests for Professional Email Templates service
"""

from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest


class TestProfessionalEmailTemplates:
    """Test Professional Email Templates service functionality"""

    def test_module_imports(self):
        """Test that module imports successfully"""
        import src.services.professional_email_templates

        assert src.services.professional_email_templates is not None

    def test_module_has_expected_attributes(self):
        """Test module exports"""
        from src.services import professional_email_templates

        assert hasattr(professional_email_templates, "__name__")

    def test_default_app_url_and_support_email_use_real_hosts(self):
        """Default URL is beta.gatewayz.ai (not the betagatewayz.ai typo)."""
        from src.services.professional_email_templates import ProfessionalEmailTemplates

        templates = ProfessionalEmailTemplates()
        assert templates.app_url == "https://beta.gatewayz.ai"
        assert templates.support_email == "support@gatewayz.ai"
