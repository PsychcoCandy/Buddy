from web_app import get_shop_subdomain_from_host


def test_host_subdomain_helper_accepts_one_valid_shop_label():
    assert (
        get_shop_subdomain_from_host("alpha.example.test:443", "example.test")
        == "alpha"
    )


def test_host_subdomain_helper_rejects_unrelated_or_nested_hosts():
    assert get_shop_subdomain_from_host("alpha.evil.test", "example.test") is None
    assert get_shop_subdomain_from_host("a.b.example.test", "example.test") is None
    assert get_shop_subdomain_from_host("example.test", "example.test") is None


def test_host_based_home_resolves_the_matching_shop(client):
    response = client.get("/", base_url="https://alpha.example.test")

    assert response.status_code == 200
    assert b"Alpha Meats" in response.data
    assert b"Welcome to Alpha Meats!" in response.data
    assert b"Test Chicken" not in response.data
    assert b'href="/menu?category=Chicken"' in response.data
    assert b'href="/menu?category=Mutton"' in response.data

    menu_response = client.get("/menu?category=Chicken", base_url="https://alpha.example.test")
    assert menu_response.status_code == 200
    assert b"Test Chicken" in menu_response.data


def test_unrelated_host_is_not_allowed_to_select_a_shop(client):
    response = client.get("/", base_url="https://alpha.evil.test")

    assert response.status_code == 404
    assert b"Shop not found." in response.data


def test_path_based_shop_route_remains_available_for_local_compatibility(client):
    response = client.get("/shop/alpha")

    assert response.status_code == 200
    assert b"Alpha Meats" in response.data
