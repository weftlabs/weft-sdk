# Weft::SearchErrorResponse

## Properties

| Name | Type | Description | Notes |
| ---- | ---- | ----------- | ----- |
| **error** | **String** | Stable error code. |  |
| **message** | **String** | Human-readable reason. Present for &#x60;CATALOG_UNAVAILABLE&#x60;. | [optional] |
| **details** | **Hash&lt;String, Object&gt;** | Optional context. Shape varies by error code. | [optional] |

## Example

```ruby
require 'weft-sdk'

instance = Weft::SearchErrorResponse.new(
  error: null,
  message: null,
  details: null
)
```
