"""Read-only attachment pagination with simulated provider responses."""
import unittest
from unittest.mock import Mock

from smartsheet_api import SmartsheetClient, SmartsheetError


class EmptyAttachmentPage(unittest.TestCase):
    def setUp(self):
        self.client=SmartsheetClient('unused')

    def test_confirmed_empty_first_page(self):
        for metadata in (dict(pageNumber=0,totalPages=0,totalCount=0),
                         dict(pageNumber=0,totalPages=0,totalCount=0,pageSize=0),
                         dict(pageNumber='0',totalCount='0'),
                         dict(pageNumber=1,totalPages=1,totalCount=0),
                         dict(pageNumber=1,totalPages=0),
                         dict(pageNumber=0,totalPages=0),dict()):
            with self.subTest(metadata=metadata):
                self.client._request=Mock(return_value=dict(metadata,data=[]))
                self.assertEqual(self.client.list_row_attachments(1,2),[])
                self.client._request.assert_called_once_with('GET','/sheets/1/rows/2/attachments',
                                                             query={'page':1,'pageSize':100})

    def test_inconsistent_totals_and_invalid_zero_pages_raise(self):
        for metadata in (dict(pageNumber=0),dict(pageNumber=0,totalPages=1),
                         dict(pageNumber=0,totalCount=1,totalPages=0),
                         dict(pageNumber=1,totalCount=0,totalPages=2),
                         dict(pageNumber=2,totalCount=0,totalPages=0),
                         dict(pageNumber=0,totalCount=0.5,totalPages=0),
                         dict(pageNumber=0,totalCount=False,totalPages=0),
                         dict(pageNumber=0,totalCount=0,pageSize=-1),
                         dict(pageNumber=1,totalPages=0,data=[{'id':1}])):
            with self.subTest(metadata=metadata):
                self.client._request=Mock(return_value={'data':[],**metadata})
                with self.assertRaises(SmartsheetError):
                    self.client.list_row_attachments(1,2)

    def test_never_treat_a_missing_second_page_as_complete(self):
        for later in (dict(pageNumber=0,totalPages=0,totalCount=0),
                      dict(pageNumber=2,totalPages=2),dict()):
            self.client._request=Mock(side_effect=[dict(data=[{'id':1}],totalPages=2),
                                                  dict(data=[],**later)])
            with self.assertRaises(SmartsheetError):
                self.client.list_row_attachments(1,2)
