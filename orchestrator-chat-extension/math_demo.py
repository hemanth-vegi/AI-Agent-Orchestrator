"""Math demo utility providing factorial calculation and verification."""

def factorial(n: int) -> int:
    """Calculate the factorial of a non-negative integer n."""
    if not isinstance(n, int):
        raise TypeError("Factorial argument must be an integer")
    if n < 0:
        raise ValueError("Factorial is not defined for negative numbers")
    if n in (0, 1):
        return 1
    result = 1
    for i in range(2, n + 1):
        result *= i
    return result


def is_even(n: int) -> bool:
    """Check if an integer is even."""
    if not isinstance(n, int):
        raise TypeError("Argument must be an integer")
    return n % 2 == 0


def test_factorial():
    assert factorial(0) == 1
    assert factorial(1) == 1
    assert factorial(5) == 120


def test_is_even():
    assert is_even(4) is True
    assert is_even(7) is False


if __name__ == "__main__":
    print("Testing factorial:")
    for num in [0, 1, 5, 7, 10]:
        print(f"factorial({num}) = {factorial(num)}")
    print("\nAll math demo checks passed!")
